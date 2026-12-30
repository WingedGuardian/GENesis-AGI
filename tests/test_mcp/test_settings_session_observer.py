"""session_observer settings validator (the observer's per-attempt timeout)."""

from __future__ import annotations

import pytest

from genesis.mcp.health.settings import _DOMAIN_REGISTRY, _DOMAIN_VALIDATORS

_validate = _DOMAIN_VALIDATORS["session_observer"]


def test_domain_registered_with_config_file():
    dom = _DOMAIN_REGISTRY["session_observer"]
    assert dom.config_filename == "session_observer.yaml"
    assert dom.readonly is False
    assert dom.needs_restart is False


@pytest.mark.parametrize("value", [10, 70, 45.5])
def test_a_number_in_range_passes(value):
    assert _validate({"attempt_timeout_s": value}) == []


@pytest.mark.parametrize("value", [9, 71, 0, -1, True, "60", None, float("nan"), float("inf"), 10**400])
def test_anything_else_is_rejected_and_names_the_range(value):
    (err,) = _validate({"attempt_timeout_s": value})
    assert "10" in err and "70" in err


def test_unknown_key_rejected_and_lists_valid():
    (err,) = _validate({"bogus": 1})
    assert "Unknown key" in err and "attempt_timeout_s" in err


def test_no_changes_is_valid():
    assert _validate({}) == []


@pytest.mark.parametrize("value", [0, 14, 14.0, 365])
def test_a_whole_number_of_days_passes(value):
    assert _validate({"backlog_max_age_days": value}) == []


@pytest.mark.parametrize("value", [-1, 1.5, True, "14", None, float("nan"), float("inf")])
def test_any_other_age_limit_is_rejected_and_says_what_is_valid(value):
    (err,) = _validate({"backlog_max_age_days": value})
    assert "backlog_max_age_days" in err and "0" in err


def test_both_keys_can_change_together():
    assert _validate({"attempt_timeout_s": 45, "backlog_max_age_days": 0}) == []


def test_unknown_key_lists_both_valid_keys():
    (err,) = _validate({"bogus": 1})
    assert "attempt_timeout_s" in err and "backlog_max_age_days" in err
