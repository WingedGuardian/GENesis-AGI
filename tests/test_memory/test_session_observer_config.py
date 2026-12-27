"""Tests for the session observer's settings (the ``session_observer`` domain)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
import yaml

import genesis.memory.session_observer_config as cfg


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch):
    monkeypatch.setattr(cfg, "_WARNED", set())


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """The base config path the loader reads, inside a tmp config dir. The
    suite already keeps the install's own overlays out (tests/conftest.py), so
    an overlay is whatever a test writes beside this file."""
    path = tmp_path / "config" / "session_observer.yaml"
    path.parent.mkdir()
    monkeypatch.setattr(cfg, "_base_path", lambda: path)
    return path


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


@pytest.mark.parametrize("value", [10, 70, 10.0, 60.5])
def test_a_number_from_10_to_70_is_a_valid_attempt_timeout(value):
    assert cfg.parse_attempt_timeout(value) == float(value)


@pytest.mark.parametrize(
    "value",
    [9.9, 70.1, 0, -5, True, False, "60", None, math.nan, math.inf, [60], {"s": 60}, 10**400],
)
def test_anything_else_is_not_a_valid_attempt_timeout(value):
    assert cfg.parse_attempt_timeout(value) is None


def test_no_config_file_gives_the_defaults_without_a_warning(config_file, caplog):
    with caplog.at_level("WARNING"):
        assert cfg.load() == cfg.ObserverSettings(attempt_timeout_s=60.0)
    assert _warnings(caplog) == []


def test_the_base_file_sets_the_attempt_timeout(config_file):
    config_file.write_text("attempt_timeout_s: 45\n")
    assert cfg.load().attempt_timeout_s == 45.0


def test_the_local_overlay_wins_over_the_base(config_file):
    config_file.write_text("attempt_timeout_s: 45\n")
    config_file.with_suffix(".local.yaml").write_text("attempt_timeout_s: 30\n")
    assert cfg.load().attempt_timeout_s == 30.0


def test_an_absent_key_takes_the_default_silently(config_file, caplog):
    config_file.write_text("some_other_key: 1\n")
    with caplog.at_level("WARNING"):
        assert cfg.load().attempt_timeout_s == 60.0
    assert _warnings(caplog) == []


def test_an_invalid_value_takes_the_default_and_is_logged_once_per_value(config_file, caplog):
    config_file.write_text("attempt_timeout_s: fast\n")
    with caplog.at_level("WARNING"):
        assert cfg.load().attempt_timeout_s == 60.0
        assert cfg.load().attempt_timeout_s == 60.0
        first = _warnings(caplog)
        assert len(first) == 1 and "'fast'" in first[0]

        # A different bad value is a different problem: it is reported too.
        config_file.write_text("attempt_timeout_s: 500\n")
        assert cfg.load().attempt_timeout_s == 60.0
        assert cfg.load().attempt_timeout_s == 60.0
    both = _warnings(caplog)
    assert len(both) == 2 and "500" in both[1]


def test_an_explicit_null_is_an_invalid_value_not_an_absent_key(config_file, caplog):
    config_file.write_text("attempt_timeout_s: null\n")
    with caplog.at_level("WARNING"):
        assert cfg.load().attempt_timeout_s == 60.0
    assert len(_warnings(caplog)) == 1


@pytest.mark.parametrize("content", ["attempt_timeout_s: [unclosed\n", "- a\n- b\n"])
def test_a_base_file_that_is_not_usable_gives_the_defaults_and_warns_once(
    config_file, caplog, content
):
    config_file.write_text(content)
    with caplog.at_level("WARNING"):
        assert cfg.load() == cfg.ObserverSettings()
        assert cfg.load() == cfg.ObserverSettings()
    assert len(_warnings(caplog)) == 1


def test_an_overlay_that_cannot_be_read_leaves_the_base_in_effect(config_file):
    config_file.write_text("attempt_timeout_s: 45\n")
    config_file.with_suffix(".local.yaml").mkdir()  # a directory where a file belongs
    assert cfg.load().attempt_timeout_s == 45.0


def test_a_merge_that_raises_leaves_the_base_in_effect(config_file, monkeypatch, caplog):
    def _boom(base, base_path):
        raise PermissionError("config dir is not readable")

    config_file.write_text("attempt_timeout_s: 45\n")
    monkeypatch.setattr(cfg, "merge_local_overlay", _boom)
    with caplog.at_level("WARNING"):
        assert cfg.load().attempt_timeout_s == 45.0
        assert cfg.load().attempt_timeout_s == 45.0
    assert len(_warnings(caplog)) == 1


def test_the_shipped_file_is_valid_and_carries_the_default():
    shipped = Path(__file__).resolve().parents[2] / "config" / "session_observer.yaml"
    values = yaml.safe_load(shipped.read_text())
    assert set(values) == set(cfg.DEFAULTS)
    assert (
        cfg.parse_attempt_timeout(values["attempt_timeout_s"]) == cfg.DEFAULTS["attempt_timeout_s"]
    )
