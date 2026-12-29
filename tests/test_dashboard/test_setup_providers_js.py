"""The setup wizard's ``setupProviders`` list (dashboard.js) against the live floor.

The wizard tells the user which key finishes setup, and the floor decides. If the
two disagree, a user who saves a valid key is asked for the same kind of key again.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from genesis.onboarding import floor as floor_mod
from genesis.onboarding.floor import (
    EMBEDDING_KEY_NAMES,
    _chain_referenced_cloud_provider_types,
    provider_key_present,
)

DASHBOARD_JS = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "genesis"
    / "dashboard"
    / "webui"
    / "js"
    / "dashboard.js"
)


@pytest.fixture
def shipped_routing_config(monkeypatch, tmp_path):
    """Read the tracked routing config without this install's ``.local.yaml`` overlay."""
    shutil.copy(floor_mod._ROUTING_CONFIG_PATH, tmp_path)
    monkeypatch.setattr(
        floor_mod, "_ROUTING_CONFIG_PATH", tmp_path / floor_mod._ROUTING_CONFIG_PATH.name
    )
    _chain_referenced_cloud_provider_types.cache_clear()
    yield
    _chain_referenced_cloud_provider_types.cache_clear()


def _setup_providers() -> list[dict[str, str]]:
    js = DASHBOARD_JS.read_text(encoding="utf-8")
    start = js.index("setupProviders: [")
    block = js[start : js.index("\n        ],", start)]
    entries = [
        dict(re.findall(r'(\w+): "([^"]*)"', line))
        for line in block.splitlines()
        if line.strip().startswith("{")
    ]
    assert entries, "no setupProviders entries found"
    return entries


def _of_kind(kind: str) -> list[dict[str, str]]:
    return [p for p in _setup_providers() if p["kind"] == kind]


def test_chat_entries_are_provider_types_the_floor_counts(shipped_routing_config):
    counted = set(_chain_referenced_cloud_provider_types())
    chat = _of_kind("chat")
    assert chat
    assert {p["providerType"] for p in chat} <= counted
    for p in chat:
        assert provider_key_present(p["providerType"], {p["keyName"]: "x"}), p


def test_embedding_entries_are_keys_the_floor_counts():
    embedding = _of_kind("embedding")
    assert embedding
    assert {p["keyName"] for p in embedding} <= set(EMBEDDING_KEY_NAMES)


def test_nvidia_nim_is_labelled_as_not_completing_setup():
    [nim] = [p for p in _setup_providers() if p["providerType"] == "nvidia_nim"]
    assert nim["kind"] == "optional"
    assert "does not complete setup" in nim["label"]
