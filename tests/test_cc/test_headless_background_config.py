"""The headless_background lever (genesis.cc.headless_background_config, #5948 A1).

``prevent`` unless something valid says ``allow``: the variable outranks the
file, an empty variable is unset, and an unknown value or a damaged file reads
as ``prevent`` with a WARNING. ``allow`` is the mode that can lose an answer.
"""

from __future__ import annotations

import logging

import pytest

from genesis.cc import headless_background_config as hb
from genesis.mcp.health.settings import (
    _DOMAIN_REGISTRY,
    _DOMAIN_VALIDATORS,
    _validate_headless_background,
)


@pytest.fixture()
def cfg_file(tmp_path, monkeypatch):
    path = tmp_path / "headless_background.yaml"
    monkeypatch.setattr(hb, "_base_path", lambda: path)
    monkeypatch.delenv(hb.ENV_VAR, raising=False)
    user_dir = tmp_path / "user-config"
    user_dir.mkdir()
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: user_dir)
    return path


def _warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == hb.__name__ and r.levelno == logging.WARNING
    ]


@pytest.mark.parametrize(
    "body,mode",
    [
        (None, "prevent"),  # no file: the default
        ("", "prevent"),  # an empty file: the default
        ("mode: prevent\n", "prevent"),
        ("mode: allow\n", "allow"),
        ("other: 1\n", "prevent"),  # no mode key: the default
    ],
)
def test_the_file_decides_when_the_variable_is_unset(cfg_file, caplog, body, mode):
    if body is not None:
        cfg_file.write_text(body)
    with caplog.at_level(logging.WARNING):
        assert hb.effective_mode() == mode
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    "body",
    [
        "mode: sometimes\n",
        "mode: ALLOW\n",
        "mode: true\n",
        "mode: null\n",  # a value that is not a mode, not damage
        "- allow\n",  # not a mapping
        "mode: allow\nbroken: [\n",  # an allow that failed to parse
    ],
)
def test_a_damaged_or_unknown_file_reads_as_prevent_with_one_warning(cfg_file, caplog, body):
    cfg_file.write_text(body)
    with caplog.at_level(logging.WARNING):
        assert hb.effective_mode() == "prevent"
    assert len(_warnings(caplog)) == 1


def test_a_dangling_symlink_is_damage_not_absence(cfg_file, caplog):
    cfg_file.symlink_to(cfg_file.parent / "gone.yaml")
    with caplog.at_level(logging.WARNING):
        assert hb.effective_mode() == "prevent"
    assert len(_warnings(caplog)) == 1


@pytest.mark.parametrize(
    "overlay,mode", [("mode: allow\n", "allow"), ("mode: prevent\n", "prevent")]
)
def test_the_user_overlay_outranks_the_shipped_file(cfg_file, overlay, mode):
    cfg_file.write_text("mode: prevent\n" if mode == "allow" else "mode: allow\n")
    (cfg_file.parent / "user-config" / "headless_background.local.yaml").write_text(overlay)
    assert hb.effective_mode() == mode


def test_a_damaged_overlay_reads_as_prevent(cfg_file):
    cfg_file.write_text("mode: allow\n")
    (cfg_file.parent / "user-config" / "headless_background.local.yaml").write_text("mode: [\n")
    assert hb.effective_mode() == "prevent"


@pytest.mark.parametrize(
    "file_mode,variable,mode",
    [
        ("allow", "prevent", "prevent"),
        ("prevent", "allow", "allow"),
        ("allow", "", "allow"),  # empty is unset: the file decides
    ],
)
def test_the_variable_outranks_the_file(cfg_file, monkeypatch, file_mode, variable, mode):
    cfg_file.write_text(f"mode: {file_mode}\n")
    monkeypatch.setenv(hb.ENV_VAR, variable)
    assert hb.effective_mode() == mode


@pytest.mark.parametrize("variable", ["yes", "Allow", " allow", "1", "off"])
def test_an_unknown_variable_reads_as_prevent_with_one_warning_per_read(
    cfg_file, monkeypatch, caplog, variable
):
    cfg_file.write_text("mode: allow\n")
    monkeypatch.setenv(hb.ENV_VAR, variable)
    with caplog.at_level(logging.WARNING):
        assert hb.effective_mode() == "prevent"
        assert hb.effective_mode() == "prevent"
    assert len(_warnings(caplog)) == 2


def test_the_shipped_file_says_prevent(monkeypatch):
    """The real config/headless_background.yaml, read through the real path."""
    monkeypatch.delenv(hb.ENV_VAR, raising=False)
    assert hb.MODES == ("prevent", "allow")
    assert hb.DEFAULT_MODE == "prevent"
    assert hb._base_path().is_file()
    assert hb.effective_mode() == "prevent"


def test_the_domain_is_registered_and_read_live():
    entry = _DOMAIN_REGISTRY["headless_background"]
    assert entry.config_filename == "headless_background.yaml"
    assert not entry.readonly and not entry.needs_restart
    assert hb.ENV_VAR in entry.description
    assert _DOMAIN_VALIDATORS["headless_background"] is _validate_headless_background


@pytest.mark.parametrize(
    "changes,ok",
    [
        ({"mode": "prevent"}, True),
        ({"mode": "allow"}, True),
        ({"mode": "off"}, False),
        ({"mode": True}, False),
        ({"mode": ["allow"]}, False),
        ({"enabled": False}, False),  # one key only
    ],
)
def test_settings_update_accepts_the_two_modes_only(changes, ok):
    assert (_validate_headless_background(changes) == []) is ok


@pytest.fixture()
def settings_dirs(tmp_path, monkeypatch):
    """The settings writer and the lever's reader on one temporary config dir,
    as on an install (base in config/, overlay in the user config dir)."""
    import genesis.mcp.health.settings as settings_mod

    cfg = tmp_path / "settings_cfg"
    cfg.mkdir()
    (cfg / "headless_background.yaml").write_text("mode: prevent\n")
    monkeypatch.setattr(settings_mod, "_CONFIG_DIR", cfg)
    monkeypatch.setattr(settings_mod, "_USER_CONFIG_DIR", cfg)
    monkeypatch.setattr(hb, "_base_path", lambda: cfg / "headless_background.yaml")
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: cfg)
    monkeypatch.delenv("GENESIS_CC_SESSION", raising=False)
    monkeypatch.delenv("GENESIS_SESSION_SUPERVISED", raising=False)
    return settings_mod


@pytest.mark.asyncio
async def test_settings_update_reaches_the_next_read(settings_dirs):
    """The real writer, then the lever: the next launch reads the new mode, no restart."""
    applied = await settings_dirs._impl_settings_update("headless_background", {"mode": "allow"})
    assert applied.get("status") == "applied", applied
    assert hb.effective_mode() == "allow"
    await settings_dirs._impl_settings_update("headless_background", {"mode": "prevent"})
    assert hb.effective_mode() == "prevent"


@pytest.mark.asyncio
async def test_an_unattended_session_cannot_choose_allow(settings_dirs, monkeypatch):
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    refused = await settings_dirs._impl_settings_update("headless_background", {"mode": "allow"})
    assert "owner-attended" in refused.get("error", ""), refused
    assert hb.effective_mode() == "prevent"
    kept = await settings_dirs._impl_settings_update("headless_background", {"mode": "prevent"})
    assert kept.get("status") == "applied", kept
    monkeypatch.setenv("GENESIS_SESSION_SUPERVISED", "1")
    attended = await settings_dirs._impl_settings_update("headless_background", {"mode": "allow"})
    assert attended.get("status") == "applied", attended


@pytest.mark.asyncio
async def test_an_unattended_session_may_send_only_prevent(settings_dirs, monkeypatch):
    """An empty update rewrites the overlay without naming a mode, which hands the
    effective mode back to the base file. Where that file says allow, an
    unattended session would have restored allow without choosing it."""
    base = settings_dirs._CONFIG_DIR / "headless_background.yaml"
    base.write_text("mode: allow\n")
    (settings_dirs._USER_CONFIG_DIR / "headless_background.local.yaml").write_text("mode: [broken\n")
    assert hb.effective_mode() == "prevent"  # the damaged overlay reads as prevent
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    refused = await settings_dirs._impl_settings_update("headless_background", {})
    assert "owner-attended" in refused.get("error", ""), refused
    assert hb.effective_mode() == "prevent"
    kept = await settings_dirs._impl_settings_update("headless_background", {"mode": "prevent"})
    assert kept.get("status") == "applied", kept
    assert hb.effective_mode() == "prevent"
