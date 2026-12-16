"""The dashboard's memory_recall save round-trips the trace toggle.

The settings editor PUTs the WHOLE config the GET served, so an unchanged
`proactive.enabled`/`profiles` echo reaches the validator on every trace
toggle. The validator deliberately refuses to edit those (engine enablement
and profile budgets stay file-edited), so the route must compare nested keys
and forward only the leaf the user changed. A genuinely edited sibling still
reaches validation and is refused. Config dirs point at temp dirs; no engine,
provider or store is touched.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml
from flask import Flask

from genesis.dashboard.api import blueprint
from genesis.mcp.health import settings as settings_mod

BASE_CONFIG = {
    "enabled": True,
    "graph_expansion": {
        "mode": "shadow",
        "max_neighbors": 10,
        "proactive_max_neighbors": 2,
        "exclude_link_types": ["contradicts"],
    },
    "entity_lane": {"mode": "off"},
    "reranker": {"mode": "live"},
    "proactive": {
        "enabled": True,
        "trace": "on",
        "profiles": {
            "cc_hook": {
                "rerank": "on",
                "budgets": {
                    "command": 1,
                    "chatter": 1,
                    "general": 3,
                    "question_decision": 6,
                    "max": 8,
                },
            },
        },
    },
}


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base_dir = tmp_path / "repo_config"
    base_dir.mkdir()
    (base_dir / "memory_recall.yaml").write_text(yaml.safe_dump(BASE_CONFIG))
    user_dir = tmp_path / "user_config"
    user_dir.mkdir()
    monkeypatch.setattr(settings_mod, "_CONFIG_DIR", base_dir)
    monkeypatch.setattr(settings_mod, "_USER_CONFIG_DIR", user_dir)
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    return {"client": app.test_client(), "overlay": user_dir / "memory_recall.local.yaml"}


def _overlay(env) -> dict:
    if not env["overlay"].is_file():
        return {}
    return yaml.safe_load(env["overlay"].read_text()) or {}


def _shown(env) -> dict:
    return env["client"].get("/api/genesis/settings/memory_recall").get_json()["config"]


def _with_trace(config: dict, trace) -> dict:
    body = copy.deepcopy(config)
    body["proactive"]["trace"] = trace
    return body


@pytest.mark.parametrize("with_snapshot", [True, False])
@pytest.mark.parametrize("trace", [False, True])
def test_trace_toggle_round_trips(env, with_snapshot, trace):
    """Trace on and off, with and without the editor's __shown snapshot: the
    unchanged proactive siblings must not be revalidated as edits."""
    env["overlay"].write_text(yaml.safe_dump({"proactive": {"trace": not trace}}))
    shown = _shown(env)
    body = _with_trace(shown, trace)
    if with_snapshot:
        body["__shown"] = shown
    resp = env["client"].put("/api/genesis/settings/memory_recall", json=body)
    assert resp.status_code == 200, resp.get_json()
    stored = _overlay(env)
    assert stored["proactive"]["trace"] is trace
    assert "enabled" not in stored["proactive"]
    assert "profiles" not in stored["proactive"]
    assert _shown(env)["proactive"]["trace"] is trace


@pytest.mark.parametrize("with_snapshot", [True, False])
def test_unchanged_full_echo_succeeds_without_writing(env, with_snapshot):
    shown = _shown(env)
    body = copy.deepcopy(shown)
    if with_snapshot:
        body["__shown"] = shown
    resp = env["client"].put("/api/genesis/settings/memory_recall", json=body)
    assert resp.status_code == 200, resp.get_json()
    assert _overlay(env) == {}


def test_minimal_trace_update_writes_the_overlay(env):
    resp = env["client"].put(
        "/api/genesis/settings/memory_recall", json={"proactive": {"trace": False}}
    )
    assert resp.status_code == 200, resp.get_json()
    assert _overlay(env) == {"proactive": {"trace": False}}


def test_changing_engine_enablement_is_refused(env):
    shown = _shown(env)
    body = copy.deepcopy(shown)
    body["proactive"]["enabled"] = False
    body["__shown"] = shown
    resp = env["client"].put("/api/genesis/settings/memory_recall", json=body)
    assert resp.status_code == 422
    assert "proactive.enabled" in str(resp.get_json())
    assert _overlay(env) == {}


def test_changing_a_profile_budget_is_refused(env):
    shown = _shown(env)
    body = copy.deepcopy(shown)
    body["proactive"]["profiles"]["cc_hook"]["budgets"]["general"] = 5
    body["__shown"] = shown
    resp = env["client"].put("/api/genesis/settings/memory_recall", json=body)
    assert resp.status_code == 422
    assert "proactive.profiles" in str(resp.get_json())
    assert _overlay(env) == {}


def test_a_refusal_names_the_editable_field(env):
    shown = _shown(env)
    body = copy.deepcopy(shown)
    body["proactive"]["enabled"] = False
    body["__shown"] = shown
    resp = env["client"].put("/api/genesis/settings/memory_recall", json=body)
    assert resp.status_code == 422
    details = " ".join(resp.get_json()["details"])
    assert "Only 'proactive.trace' is editable" in details


def test_existing_overlay_values_are_preserved(env):
    env["overlay"].write_text(
        yaml.safe_dump(
            {
                "graph_expansion": {"mode": "live"},
                "proactive": {
                    "enabled": False,
                    "trace": "on",
                    "profiles": {"cc_hook": {"budgets": {"general": 5}}},
                },
            }
        )
    )
    shown = _shown(env)
    body = _with_trace(shown, False)
    body["__shown"] = shown
    resp = env["client"].put("/api/genesis/settings/memory_recall", json=body)
    assert resp.status_code == 200, resp.get_json()
    stored = _overlay(env)
    assert stored["graph_expansion"]["mode"] == "live"
    assert stored["proactive"]["enabled"] is False
    assert stored["proactive"]["profiles"]["cc_hook"]["budgets"]["general"] == 5
    assert stored["proactive"]["trace"] is False


def test_a_changed_unrelated_leaf_still_validates(env):
    shown = _shown(env)
    body = copy.deepcopy(shown)
    body["graph_expansion"]["max_neighbors"] = 11
    body["__shown"] = shown
    resp = env["client"].put("/api/genesis/settings/memory_recall", json=body)
    assert resp.status_code == 200, resp.get_json()
    assert _overlay(env)["graph_expansion"] == {"max_neighbors": 11}


def test_a_type_change_is_not_taken_as_unchanged(env):
    shown = _shown(env)
    body = copy.deepcopy(shown)
    body["proactive"]["trace"] = 1
    body["__shown"] = shown
    resp = env["client"].put("/api/genesis/settings/memory_recall", json=body)
    assert resp.status_code == 422
    assert "on/off or a boolean" in str(resp.get_json())
    assert _overlay(env) == {}


def test_the_snapshot_itself_is_never_written(env):
    shown = _shown(env)
    body = _with_trace(shown, False)
    body["__shown"] = shown
    resp = env["client"].put("/api/genesis/settings/memory_recall", json=body)
    assert resp.status_code == 200, resp.get_json()
    assert "__shown" not in _overlay(env)


def test_graphstore_changed_keys_diffs_nested_blocks_key_by_key():
    """`_changed_keys` also serves `graphstore`: editing one key inside a
    nested block forwards only that changed leaf rather than the whole block."""
    from genesis.dashboard.routes.settings import _changed_keys

    shown = {
        "enabled": True,
        "mode": "falkordb",
        "falkordb": {"socket": "/run/falkordb.sock", "timeout_ms": 500},
    }
    submitted = {
        "enabled": True,
        "mode": "falkordb",
        "falkordb": {"socket": "/run/falkordb.sock", "timeout_ms": 1000},
    }
    assert _changed_keys("graphstore.yaml", submitted, shown=shown) == {
        "falkordb": {"timeout_ms": 1000}
    }
