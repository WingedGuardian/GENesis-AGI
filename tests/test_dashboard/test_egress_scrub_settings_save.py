"""The dashboard settings writer applies the egress scrub's attended rule
(spec AM-22; #6303 review c5113634820): only a signed-in session may turn the
scrub down; the internal bearer a background session holds may not."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from flask import Flask

from genesis.dashboard.api import blueprint
from genesis.dashboard.routes import settings as route
from genesis.mcp.health import settings as settings_mod


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base_dir = tmp_path / "repo_config"
    base_dir.mkdir()
    (base_dir / "egress_scrub.yaml").write_text(yaml.safe_dump({"mode": "enforce"}))
    user_dir = tmp_path / "user_config"
    user_dir.mkdir()
    monkeypatch.setattr(settings_mod, "_CONFIG_DIR", base_dir)
    monkeypatch.setattr(settings_mod, "_USER_CONFIG_DIR", user_dir)
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    return {"client": app.test_client(), "overlay": user_dir / "egress_scrub.local.yaml"}


@pytest.mark.parametrize("mode", ["off", "report_only"])
def test_a_caller_that_is_not_signed_in_cannot_turn_the_scrub_down(env, monkeypatch, mode):
    monkeypatch.setattr(route, "has_verified_credential", lambda: False)
    resp = env["client"].put("/api/genesis/settings/egress_scrub", json={"mode": mode})
    assert resp.status_code == 403
    assert not env["overlay"].exists()


def test_a_signed_in_session_can_and_anyone_may_enforce(env, monkeypatch):
    monkeypatch.setattr(route, "has_verified_credential", lambda: False)
    assert env["client"].put("/api/genesis/settings/egress_scrub", json={"mode": "enforce"}).status_code == 200
    monkeypatch.setattr(route, "has_verified_credential", lambda: True)
    assert env["client"].put("/api/genesis/settings/egress_scrub", json={"mode": "off"}).status_code == 200
    assert yaml.safe_load(env["overlay"].read_text()) == {"mode": "off"}


def test_a_passwordless_install_is_told_how_to_sign_in(env, monkeypatch):
    """#6303 audit 6."""
    monkeypatch.setattr(route, "has_verified_credential", lambda: False)
    monkeypatch.setattr(route, "get_dashboard_password", lambda: None)
    resp = env["client"].put("/api/genesis/settings/egress_scrub", json={"mode": "off"})
    assert resp.status_code == 403
    assert "DASHBOARD_PASSWORD" in resp.get_json()["error"]

