"""The dashboard raw editor and runtime agree on which YAML is in force."""

import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import AsyncMock

import pytest
from flask import Flask

from genesis import _config_overlay
from genesis.autonomy.cli_policy import load_autonomous_cli_policy
from genesis.dashboard import auth
from genesis.dashboard.api import blueprint
from genesis.dashboard.routes import config, settings
from genesis.recon.github_discovery import _load_topics

_URL = "/api/genesis/config-files/"


@pytest.fixture
def editor(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True)

    git("init", "-q")
    base = repo / "config"
    base.mkdir()
    (repo / ".gitignore").write_text("config/*.local.yaml\n")
    (base / "autonomous_cli_policy.yaml").write_text("manual_approval_required: true\n")
    (base / "github_discovery_topics.yaml").write_text("topics: [shipped]\n")
    (base / "protected_paths.yaml").write_text("{}\n")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
        "-c", "core.hooksPath=/dev/null", "commit", "-qm", "Base")
    user = tmp_path / "user"
    user.mkdir()
    monkeypatch.setattr(config, "_CONFIG_DIR", base)
    monkeypatch.setattr(_config_overlay, "_user_config_dir", lambda: user)
    monkeypatch.setattr(auth, "has_verified_credential", lambda: True)
    notify = AsyncMock()
    monkeypatch.setattr(settings, "_notify_gate_disabled", notify)
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="fixture")
    app.register_blueprint(blueprint)
    return app.test_client(), base, user, git, notify


def _save(client, name, content, **options):
    opened = client.get(_URL + name).get_json()
    return client.put(_URL + name, json={"content": content, "version": opened.get("version"), **options})


def test_save_creates_user_overlay_and_runtime_reads_it(editor):
    client, base, user, git, _ = editor
    name = "autonomous_cli_policy.yaml"
    content = "# owner comment\nreask_interval_hours: 2\n"
    assert client.get(_URL + name).get_json()["content"] == ""
    response = _save(client, name, content)
    assert response.status_code == 200, response.get_json()
    assert (user / "autonomous_cli_policy.local.yaml").read_text() == content
    assert _config_overlay.merge_local_overlay({}, base / name)["reask_interval_hours"] == 2
    assert client.get(_URL + name).get_json()["content"] == content
    assert git("status", "--porcelain") == ""


@pytest.mark.parametrize("confirmed", [None, False, "true", 1, True])
def test_gate_requires_a_literal_confirmation(editor, confirmed):
    client, base, user, git, notify = editor
    name = "autonomous_cli_policy.yaml"
    response = _save(client, name, "manual_approval_required: false\n",
                     confirm_disable_approval_gate=confirmed)
    assert response.status_code == (200 if confirmed is True else 409)
    assert (user / "autonomous_cli_policy.local.yaml").exists() == (confirmed is True)
    assert load_autonomous_cli_policy(base / name).manual_approval_required == (confirmed is not True)
    assert notify.await_count == int(confirmed is True)
    assert git("status", "--porcelain") == ""


def test_protected_file_and_direct_alias_are_refused(editor):
    client, base, _, _, _ = editor
    (base / "protected_paths.local.yaml").write_text("{}\n")
    for name in ("protected_paths.yaml", "protected_paths.local.yaml"):
        response = _save(client, name, "new: value\n")
        assert response.status_code in (403, 404)
    assert "read-only" in client.get(_URL + "protected_paths.yaml").get_json()["reason"].lower()
    structured = client.put("/api/genesis/settings/recon_schedules", json={"example": True})
    assert structured.status_code == 403 and "recon_config" in structured.get_json()["error"]


def test_yaml_requests_select_existing_canonical_checkout_paths(editor):
    client, base, user, _, _ = editor
    outside = user / "private.yaml"
    outside.write_text("private: marker\n")
    (base / "public_alias.yaml").symlink_to(outside)
    (base / "alias").symlink_to(user, target_is_directory=True)
    (base / "group").mkdir()
    (base / "group" / "example.yaml").write_text("readable: fixture\n")
    for name in ("public_alias.yaml", "alias/private.yaml", "../user/private.yaml", "group/../public_alias.yaml"):
        assert client.get(_URL + name).status_code == 404
        assert client.put(_URL + name, json={"content": "changed: fixture"}).status_code == 404
    response = client.get(_URL + "group/example.yaml")
    assert response.status_code == 200
    assert response.get_json()["content"] == "readable: fixture\n"
    assert outside.read_text() == "private: marker\n"


def test_topics_save_updates_the_sibling_reader(editor):
    client, base, user, git, _ = editor
    name = "github_discovery_topics.yaml"
    response = _save(client, name, "topics: [local, shipped]\n")
    assert response.status_code == 200, response.get_json()
    assert _load_topics(base / name) == ["shipped", "local"]
    assert not (user / "github_discovery_topics.local.yaml").exists()
    assert git("status", "--porcelain") == ""


def test_shadowed_sibling_and_private_read(editor, monkeypatch):
    client, base, user, _, _ = editor
    alias = "autonomous_cli_policy.local.yaml"
    (base / alias).write_text("# sibling\n")
    (user / alias).write_text("# sensitive marker\n")
    response = client.get(_URL + "autonomous_cli_policy.yaml")
    assert response.get_json()["content"] == "# sensitive marker\n"
    assert "ignored" in response.get_json()["warning"]
    monkeypatch.setattr(auth, "has_verified_credential", lambda: False)
    response = client.get(_URL + "autonomous_cli_policy.yaml")
    assert response.status_code == 403
    assert b"sensitive marker" not in response.data


def test_public_open_cannot_switch_to_new_private_source(editor, monkeypatch):
    from genesis.dashboard import _yaml_editor

    client, _, user, _, _ = editor
    target = user / "autonomous_cli_policy.local.yaml"

    def authenticate():
        target.write_text("# sensitive marker\n")
        return False

    original_read = _yaml_editor.read

    def read_after_creation(edit, source):
        authenticate()
        return original_read(edit, source)

    monkeypatch.setattr(auth, "has_verified_credential", lambda: False)
    monkeypatch.setattr(_yaml_editor, "read", read_after_creation)
    response = client.get(_URL + "autonomous_cli_policy.yaml")
    assert response.status_code == 200
    assert response.get_json()["content"] == ""
    assert response.get_json()["editable"] is False


def test_invalid_yaml_preserves_existing_bytes(editor):
    client, _, user, _, _ = editor
    overlay = user / "autonomous_cli_policy.local.yaml"
    overlay.write_text("# keep me\n")
    response = _save(client, "autonomous_cli_policy.yaml", "bad: [")
    assert response.status_code == 422
    assert overlay.read_text() == "# keep me\n"


def test_existing_sibling_stays_the_destination(editor):
    client, base, user, git, _ = editor
    name = "autonomous_cli_policy.yaml"
    sibling = base / "autonomous_cli_policy.local.yaml"
    sibling.write_text("# change me\n")
    assert _save(client, name, "reask_interval_hours: 3\n").status_code == 200
    assert _config_overlay.merge_local_overlay({}, base / name)["reask_interval_hours"] == 3
    assert sibling.is_file() and not (user / sibling.name).exists()
    assert git("status", "--porcelain") == ""


def test_tracked_sibling_is_never_replaced(editor):
    client, base, user, git, _ = editor
    name = "autonomous_cli_policy.yaml"
    sibling = base / "autonomous_cli_policy.local.yaml"
    sibling.write_text("# tracked\n")
    git("add", "-f", str(sibling))
    before = git("status", "--porcelain")
    assert _save(client, name, "reask_interval_hours: 3\n").status_code == 422
    assert sibling.read_text() == "# tracked\n"
    assert git("status", "--porcelain") == before
    assert not (user / sibling.name).exists()


@pytest.mark.parametrize("source", ["base", "environment"])
def test_deleting_override_cannot_disable_gate_unconfirmed(editor, monkeypatch, source):
    client, base, user, _, _ = editor
    name = "autonomous_cli_policy.yaml"
    (base / name).write_text("manual_approval_required: false\n" if source == "base" else "{}\n")
    monkeypatch.setenv("GENESIS_AUTONOMOUS_CLI_APPROVAL_ENABLED", "off")
    overlay = user / "autonomous_cli_policy.local.yaml"
    overlay.write_text("manual_approval_required: true\n")
    assert _save(client, name, "").status_code == 409
    assert load_autonomous_cli_policy(base / name).manual_approval_required is True
    assert overlay.read_text() == "manual_approval_required: true\n"


def test_version_covers_a_change_in_destination(editor):
    client, base, user, _, _ = editor
    name = "autonomous_cli_policy.yaml"
    sibling = base / "autonomous_cli_policy.local.yaml"
    sibling.write_text("# original\n")
    opened = client.get(_URL + name).get_json()
    (user / sibling.name).write_text("# original\n")
    response = client.put(_URL + name, json={
        "content": "reask_interval_hours: 3\n", "version": opened["version"],
    })
    assert response.status_code == 409
    assert (user / sibling.name).read_text() == sibling.read_text() == "# original\n"


def test_two_dashboard_saves_cannot_replace_the_same_version(editor):
    client, _, user, _, _ = editor
    name = "autonomous_cli_policy.yaml"
    overlay = user / "autonomous_cli_policy.local.yaml"
    overlay.write_text("# original\n")
    version = client.get(_URL + name).get_json()["version"]
    start = Barrier(2, timeout=5)

    def save(hours):
        editor = client.application.test_client()
        start.wait()
        content = f"reask_interval_hours: {hours}\n"
        response = editor.put(_URL + name, json={"version": version, "content": content})
        return response.status_code, content

    with ThreadPoolExecutor(2) as pool:
        results = sorted(pool.map(save, (3, 7)))
    assert [status for status, _ in results] == [200, 409]
    assert overlay.read_text() == results[0][1]


def test_outreach_save_uses_the_whole_file_reader(editor, monkeypatch):
    from genesis.outreach import config as outreach_config

    client, base, user, _, _ = editor
    name = "outreach.yaml"
    (base / name).write_text("thresholds:\n  alert: 0.2\n")
    monkeypatch.setattr(outreach_config, "_REPO_CONFIG", base / name)
    monkeypatch.setattr(outreach_config, "_USER_CONFIG", user / name)
    assert "0.2" in client.get(_URL + name).get_json()["content"]
    submitted = "thresholds:\n  alert: 0.7\n"
    response = _save(client, name, submitted)
    assert response.status_code == 200, response.get_json()
    assert outreach_config.load_outreach_config().thresholds["alert"] == 0.7
    assert (user / name).read_text() == submitted
    assert "0.2" in (base / name).read_text()
    assert _save(client, name, "channel_preferences: invalid\n").status_code == 422
    assert (user / name).read_text() == submitted


def test_fixing_an_invalid_local_file_uses_the_same_version_check(editor):
    client, _, user, _, _ = editor
    overlay = user / "autonomous_cli_policy.local.yaml"
    overlay.write_text("invalid: [\n")
    assert _save(client, "autonomous_cli_policy.yaml", "reask_interval_hours: 3\n").status_code == 200
    assert overlay.read_text() == "reask_interval_hours: 3\n"


def test_whole_topology_must_describe_repositories(editor, monkeypatch):
    client, base, user, _, _ = editor
    name = "repo_topology.yaml"
    monkeypatch.delenv("REPO_TOPOLOGY_PATH", raising=False)
    shipped = "repos: {example: {remotes: [example/repo]}}\n"
    (base / name).write_text(shipped)
    assert _save(client, name, "settings: {}\n").status_code == 422
    valid = shipped + "settings: {max_files: 20}\n"
    assert _save(client, name, valid).status_code == 200
    assert (user / name).read_text() == valid
    assert (base / name).read_text() == shipped
    assert _save(client, name, "repos: {example: {remotes: []}}\n").status_code == 422


def test_graphstore_can_remove_an_explicit_mode(editor, monkeypatch):
    from genesis.memory import graphstore_config

    client, base, user, _, _ = editor
    name = "graphstore.yaml"
    (base / name).write_text("enabled: true\nmode: falkordb\n")
    overlay = user / "graphstore.local.yaml"
    overlay.write_text("mode: falkordb\n")
    monkeypatch.setattr(graphstore_config, "engine_unit_present", lambda: False)
    assert _save(client, name, "").status_code == 200
    assert overlay.read_text() == ""


def test_raw_ego_edit_uses_runtime_defaults_for_a_partial_base(editor, monkeypatch):
    from genesis.ego import config as ego

    client, base, user, _, _ = editor
    name = "ego.yaml"
    (base / name).write_text("cadence_minutes: 30\n")
    (user / name).write_text("cadence_minutes: 45\n")
    monkeypatch.setattr(ego, "_USER_CONFIG", user / name)
    monkeypatch.setattr(ego, "_REPO_CONFIG", base / name)
    content = "continuous_wake_base_seconds: 90\n"
    response = _save(client, name, content)
    assert response.status_code == 200, response.get_json()
    assert ego.load_ego_config().continuous_wake_base_seconds == 90


def test_raw_channels_preserves_the_runtime_per_model_effort_setting(editor, monkeypatch):
    from genesis.channels.config import default_effort_for_model
    from genesis.mcp.health import settings as settings_runtime

    client, base, user, _, _ = editor
    name = "channels.yaml"
    (base / name).write_text("telegram: {default_model: sonnet, default_effort: medium, default_effort_by_model: {}}\n")
    monkeypatch.setattr(settings_runtime, "_CONFIG_DIR", base)
    monkeypatch.setattr(settings_runtime, "_USER_CONFIG_DIR", user)
    submitted = "telegram:\n  default_effort_by_model: {sonnet: high, opus: medium}\n"
    response = _save(client, name, submitted)
    assert response.status_code == 200, response.get_json()
    assert default_effort_for_model("telegram", "sonnet") == "high"
    assert default_effort_for_model("telegram", "opus") == "medium"
    invalid = _save(client, name, submitted.replace("high", "not-an-effort"))
    assert invalid.status_code == 422
    assert (user / "channels.local.yaml").read_text() == submitted


def test_raw_memory_recall_validates_documented_proactive_profile_overrides(editor, monkeypatch):
    from genesis.mcp.health.settings import _validate_memory_recall
    from genesis.memory import graph_expansion, proactive

    client, base, user, _, _ = editor
    name = "memory_recall.yaml"
    (base / name).write_text("proactive: {enabled: true, profiles: {}}\n")
    monkeypatch.setattr(graph_expansion, "_base_path", lambda: base / name)
    monkeypatch.setattr(graph_expansion, "_config_cache", None)
    settings_text = (
        "proactive:\n  enabled: false\n  profiles:\n    cc_hook:\n"
        "      rerank: off\n      budgets: {command: 0, max: 3}\n"
    )
    response = _save(client, name, settings_text)
    assert response.status_code == 200, response.get_json()
    assert not proactive.proactive_enabled()
    assert proactive._budget_for("command", "cc_hook") == (0, 3)
    assert not proactive._rerank_for("cc_hook")
    invalid = _save(client, name, settings_text.replace("max: 3", "max: -1"))
    assert invalid.status_code == 422
    assert (user / "memory_recall.local.yaml").read_text() == settings_text
    assert _validate_memory_recall({"proactive": {"enabled": False}})


def test_raw_yaml_preserves_the_worklog_public_posting_approval_gate(editor):
    client, base, user, _, _ = editor
    name = "contributor_worklog.yaml"
    (base / name).write_text("require_approval: true\n")
    response = _save(client, name, "require_approval: false\n")
    assert response.status_code == 422
    assert not (user / "contributor_worklog.local.yaml").exists()


def test_raw_roster_validates_against_the_complete_prospective_model(editor, monkeypatch):
    client, base, user, _, _ = editor
    name = "cc_roster.yaml"
    definitions = (
        "models:\n  fixture:\n    anthropic_base_url: https://example.invalid\n"
        "    model_id: model-a\n    auth_env: GENESIS_TEST_ROSTER_KEY\n"
    )
    (base / name).write_text("default: claude\nmodels: {claude: {native_subscription: true}}\n")
    (user / "cc_roster.local.yaml").write_text(definitions)
    monkeypatch.setenv("GENESIS_TEST_ROSTER_KEY", "synthetic")
    response = _save(client, name, "default: fixture\n" + definitions.replace("model-a", "model-b"))
    assert response.status_code == 200, response.get_json()
    effective = _config_overlay.merge_local_overlay({}, base / name)
    assert effective["default"] == "fixture" and effective["models"]["fixture"]["model_id"] == "model-b"
    overlay = user / "cc_roster.local.yaml"
    previous = overlay.read_text()
    response = _save(client, name, previous.replace("    auth_env: GENESIS_TEST_ROSTER_KEY\n", ""))
    assert response.status_code == 422
    assert overlay.read_text() == previous
    response = _save(client, name, previous + "    failover_order: invalid\n")
    assert response.status_code == 422
    assert overlay.read_text() == previous
    response = _save(client, name, "default: claude\nmodels: {claude: false}\n")
    assert response.status_code == 422
    assert overlay.read_text() == previous
