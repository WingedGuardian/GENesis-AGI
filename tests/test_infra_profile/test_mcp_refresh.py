"""infrastructure_profile MCP tool: a refresh sees the host plane the server sees (#5844).

The MCP server is a session child with no GenesisRuntime, so it must build the
guardian link from guardian_remote.yaml itself. Without it every MCP refresh
reported "no guardian configured" and wrote that over the good profile.
"""

from __future__ import annotations

import pytest

import genesis.observability.health as health_mod
from genesis.infra_profile import service, store
from genesis.mcp.health.infrastructure_profile import _impl_infrastructure_profile
from tests.test_infra_profile.test_collectors_host import _LIVE_BLOB, _FakeRemote


@pytest.fixture
def redirected_paths(tmp_path, monkeypatch):
    import genesis.infra_profile.claude_md as claude_md_mod
    import genesis.infra_profile.paths as paths_mod

    monkeypatch.setattr(paths_mod, "PROFILE_DIR", tmp_path)
    monkeypatch.setattr(store, "PROFILE_PATH", tmp_path / "profile.json")
    monkeypatch.setattr(store, "ANNOTATIONS_PATH", tmp_path / "annotations.json")
    monkeypatch.setattr(service, "DOC_PATH", tmp_path / "INFRASTRUCTURE.md")
    monkeypatch.setattr(service, "SHARED_DOC_PATH", tmp_path / "shared" / "INFRASTRUCTURE.md")
    monkeypatch.setattr(claude_md_mod, "CLAUDE_MD_PATH", tmp_path / "CLAUDE.md")
    return tmp_path


def _guardian_config(monkeypatch, remote):
    monkeypatch.setattr(health_mod, "_load_guardian_remote_from_config", lambda: remote)


async def test_refresh_passes_the_configured_guardian(redirected_paths, monkeypatch):
    sentinel = object()
    _guardian_config(monkeypatch, sentinel)
    seen = {}

    async def fake_refresh(reason, **kwargs):
        seen["reason"] = reason
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(service, "refresh", fake_refresh)
    await _impl_infrastructure_profile(refresh=True)

    assert seen["reason"] == "mcp"
    assert seen["guardian_remote"] is sentinel
    assert seen["router"] is None


async def test_mcp_refresh_keeps_a_reachable_host_plane(redirected_paths, monkeypatch):
    _guardian_config(monkeypatch, _FakeRemote(_LIVE_BLOB))

    result = await _impl_infrastructure_profile(refresh=True)

    assert result["planes"]["host"]["available"] is True
    assert result["sections"]["host_system"]["status"] == "ok"
    persisted = store.load_profile(redirected_paths / "profile.json")
    assert persisted["planes"]["host"]["available"] is True
    assert "no guardian configured" not in (redirected_paths / "INFRASTRUCTURE.md").read_text()


async def test_mcp_refresh_without_guardian_config_still_says_so(redirected_paths, monkeypatch):
    # No guardian_remote.yaml: the server has no link either, so "unavailable" is the truth.
    _guardian_config(monkeypatch, None)

    result = await _impl_infrastructure_profile(refresh=True)

    assert result["planes"]["host"]["available"] is False
    assert "no guardian" in result["planes"]["host"]["reason"]
