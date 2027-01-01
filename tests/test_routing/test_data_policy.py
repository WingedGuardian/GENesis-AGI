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


def _scrubbed_after_fallback(base_entry: dict, overlay_entry: dict) -> bool:
    """Run a rejected overlay's provider entry through the real fallback, then
    read the result as the loader and the delegate do."""
    from genesis.routing.config import _data_policy
    from genesis.routing.litellm_delegate import scrubs_before_send
    from genesis.routing.types import ProviderConfig

    base = {"p": {"model": "m", **base_entry}}
    routing_config._restrict_providers(base, {"p": dict(overlay_entry)}, [])
    entry = base["p"]
    is_free = entry.get("free") is True
    cfg = ProviderConfig(
        name="p", provider_type=entry["type"], model_id="m", is_free=is_free, rpm_limit=None, open_duration_s=120,
        data_policy=_data_policy("p", entry.get("data_policy"), entry["type"], is_free),
    )
    return scrubs_before_send(cfg)


@pytest.mark.parametrize(
    ("base", "overlay", "scrubbed"),
    [
        # Round 1 (c5113607351): an overlay asks for the scrub on a paid provider.
        ({"type": "openrouter", "free": False}, {"data_policy": "trains"}, True),
        ({"type": "openrouter", "free": False, "data_policy": "no_train"}, {"data_policy": "trains"}, True),
        ({"type": "ollama", "free": True, "data_policy": "local"}, {"data_policy": "no_train"}, True),
        ({"type": "ollama", "free": True, "data_policy": "local"}, {"data_policy": ["trains"]}, True),
        # An overlay never loosens it.
        ({"type": "groq", "free": True, "data_policy": "trains"}, {"data_policy": "no_train"}, True),
        ({"type": "groq", "free": True, "data_policy": "trains"}, {"data_policy": "local"}, True),
        ({"type": "groq", "free": True, "data_policy": "no_train"}, {"data_policy": None}, True),
        # Round 3 (Codex 5114169820 and its class audit): through another field.
        ({"type": "groq", "free": True, "data_policy": "no_train"}, {"free": "true", "data_policy": "no_train"}, True),
        ({"type": "groq", "free": True, "data_policy": "no_train"}, {"free": "true"}, True),
        ({"type": "groq", "free": True, "data_policy": "no_train"}, {"free": False}, True),
        ({"type": "groq", "free": True, "data_policy": "no_train"}, {"free": None}, True),
        ({"type": "groq", "free": True}, {"free": False}, True),
        ({"type": "openrouter", "free": False, "data_policy": "no_train"}, {"free": True}, True),
        ({"type": "openrouter", "free": False}, {"free": "yes"}, True),
        # Nothing asks for it: it stays off.
        ({"type": "openrouter", "free": False, "data_policy": "no_train"}, {"keep_alive": "5m"}, False),
        ({"type": "ollama", "free": True, "data_policy": "local"}, {"free": "yes"}, False),
        ({"type": "openrouter", "free": False, "data_policy": "no_train"}, {"free": False}, False),
    ],
)
def test_a_rejected_overlay_keeps_any_scrub_the_base_or_the_overlay_asks_for(base, overlay, scrubbed):
    """#6303 rounds 1 and 3: after the field rules, one pass keeps the egress
    scrub when the base scrubs the provider or the overlay would have."""
    assert _scrubbed_after_fallback(base, overlay) is scrubbed


def test_a_rejected_overlay_marking_a_paid_provider_trains_keeps_it_scrubbed():
    """#6303 review (c5113607351), through the real fallback path."""
    base = {"paid": {"type": "openrouter", "model": "m", "free": False}}
    kept: list[str] = []
    routing_config._restrict_providers(base, {"paid": {"data_policy": "trains"}}, kept)
    assert base["paid"]["data_policy"] == "trains"
    assert kept == ["provider paid data_policy trains"]
