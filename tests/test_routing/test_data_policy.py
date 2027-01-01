"""data_policy on providers (spec D17, D18), the egress_scrub settings domain
(D28) and its health alert (D25)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from genesis.routing import config as routing_config
from genesis.routing.config import load_config_from_string
from genesis.security import egress_scrub as es

_SHIPPED = Path(__file__).resolve().parents[2] / "config" / "model_routing.yaml"


def _one(provider_yaml: str):
    text = "providers:\n  p:\n" + provider_yaml + "call_sites: {}\n"
    return load_config_from_string(text, check_api_keys=False).providers["p"]


@pytest.fixture(autouse=True)
def _fresh_warnings():
    routing_config._data_policy_warned.clear()


def test_shipped_values():
    """D18, per provider type; every free provider carries a value (D17)."""
    cfg = load_config_from_string(_SHIPPED.read_text(encoding="utf-8"), check_api_keys=False)
    expected = {
        "groq": "no_train",
        "google": "trains",
        "mistral": "trains",
        "openrouter": "trains",
        "nvidia_nim": "trains",
        "ollama": "local",
        "lmstudio": "local",
    }
    raw = __import__("yaml").safe_load(_SHIPPED.read_text(encoding="utf-8"))["providers"]
    for name, p in cfg.providers.items():
        if p.is_free:
            assert raw[name].get("data_policy") == expected[p.provider_type], name
    assert raw["github-o3mini"]["data_policy"] == "trains"


@pytest.mark.parametrize(
    ("entry", "policy", "warned"),
    [
        ("    type: groq\n    model: m\n    free: true\n", "trains", "sets no data_policy"),
        (
            "    type: groq\n    model: m\n    free: true\n    data_policy: never\n",
            "trains",
            "unknown data_policy",
        ),
        (
            "    type: groq\n    model: m\n    free: true\n    data_policy: local\n",
            "trains",
            "data_policy local on a groq",
        ),
        ("    type: ollama\n    model: m\n    free: true\n    data_policy: local\n", "local", None),
        (
            "    type: groq\n    model: m\n    free: true\n    data_policy: no_train\n",
            "no_train",
            None,
        ),
        ("    type: openrouter\n    model: m\n    free: false\n", None, None),
        (
            "    type: openrouter\n    model: m\n    free: false\n    data_policy: trains\n",
            "trains",
            None,
        ),
    ],
)
def test_parse_rules(entry, policy, warned, caplog):
    with caplog.at_level(logging.WARNING, logger="genesis.routing.config"):
        assert _one(entry).data_policy == policy
        _one(entry)  # a second load does not warn again
    lines = [r.getMessage() for r in caplog.records if "data_policy" in r.getMessage()]
    if warned:
        assert len(lines) == 1 and warned in lines[0]
    else:
        assert lines == []


def test_settings_validator():
    from genesis.mcp.health.settings import _DOMAIN_REGISTRY, _DOMAIN_VALIDATORS

    validate = _DOMAIN_VALIDATORS["egress_scrub"]
    assert _DOMAIN_REGISTRY["egress_scrub"].config_filename == "egress_scrub.yaml"
    for mode in ("enforce", "report_only", "off"):
        assert validate({"mode": mode}) == []
    assert validate({"mode": "sometimes"})
    assert validate({"strength": 3})


async def test_health_alert_while_a_scrub_failure_stands(monkeypatch):
    """D25: the alert stands from the first failure to the next success."""
    from genesis.mcp.health import errors as health_errors

    monkeypatch.setattr(es, "_failure", {"cause": "credential scrubber unavailable", "since": 0.0})
    alerts, ids = await health_errors._compute_alerts()
    assert "egress_scrub:failed" in ids
    (alert,) = [a for a in alerts if a["id"] == "egress_scrub:failed"]
    assert "credential scrubber unavailable" in alert["message"]

    monkeypatch.setattr(es, "_failure", None)
    _, ids = await health_errors._compute_alerts()
    assert "egress_scrub:failed" not in ids


async def test_an_unattended_session_cannot_turn_the_scrub_down(monkeypatch):
    """Security review W1: only an owner-attended session may set anything but enforce."""
    from genesis.mcp.health.settings import _impl_settings_update

    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    monkeypatch.delenv("GENESIS_SESSION_SUPERVISED", raising=False)
    for mode in ("off", "report_only"):
        result = await _impl_settings_update("egress_scrub", {"mode": mode})
        assert "owner-attended" in result["error"]


async def test_the_alert_stands_when_the_scrub_module_will_not_load(monkeypatch):
    """Review 5 (D25)."""
    import builtins

    from genesis.mcp.health import errors as health_errors

    real_import = builtins.__import__

    def failing(name, *args, **kwargs):
        if name == "genesis.security.egress_scrub":
            raise ImportError("broken deploy")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", failing)
    alerts, ids = await health_errors._compute_alerts()
    assert "egress_scrub:failed" in ids


@pytest.mark.parametrize("value", ["[trains]", "{policy: trains}", "7"])
def test_a_non_string_value_reads_as_trains(value):
    """#6303 review (c5113607358): a list, mapping or number never raises."""
    entry = f"    type: groq\n    model: m\n    free: true\n    data_policy: {value}\n"
    assert _one(entry).data_policy == "trains"


@pytest.mark.parametrize(
    ("base", "overlay", "ptype", "free", "kept"),
    [
        (None, "trains", "openrouter", False, "trains"),  # paid, marked trains: stays scrubbed
        ("no_train", "trains", "openrouter", False, "trains"),
        ("local", "no_train", "ollama", True, "no_train"),
        ("local", ["trains"], "ollama", True, "trains"),
        ("local", "no_train", "openrouter", False, None),  # local on a hosted type reads as trains
        ("trains", "no_train", "groq", True, None),  # an overlay never loosens it
        ("trains", "local", "groq", True, None),
        ("no_train", None, "groq", True, "trains"),  # an explicit null on a free provider reads as trains
        (None, "no_train", "groq", True, None),  # unset on a free provider already reads as trains
    ],
)
def test_a_rejected_overlay_keeps_the_stricter_policy(base, overlay, ptype, free, kept):
    """#6303 review (c5113607351) and its audit: the policy that scrubs more wins,
    with both values read as the loader reads them."""
    from genesis.routing.config import _stricter_data_policy

    assert _stricter_data_policy(base, overlay, ptype, free) == kept


def test_a_rejected_overlay_marking_a_paid_provider_trains_keeps_it_scrubbed():
    """#6303 review (c5113607351), through the real fallback path."""
    base = {"paid": {"type": "openrouter", "model": "m", "free": False}}
    kept: list[str] = []
    routing_config._restrict_providers(base, {"paid": {"data_policy": "trains"}}, kept)
    assert base["paid"]["data_policy"] == "trains"
    assert kept == ["provider paid data_policy trains"]

