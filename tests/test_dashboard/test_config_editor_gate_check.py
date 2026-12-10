"""The raw config editor cannot turn the approval gate off silently.

The settings page asks for confirmation before ``manual_approval_required``
goes off, and announces it. The raw editor (PUT /api/genesis/config-files/...)
writes ``autonomous_cli_policy.yaml`` or its local overlay as text, so it must
judge the gate the way the gate reads it: base plus the overlay it loads,
with any falsy value counting as off.
"""

from __future__ import annotations

import pytest
from flask import Flask

from genesis.dashboard.api import blueprint

BASE = "autonomous_cli_policy.yaml"
LOCAL = "autonomous_cli_policy.local.yaml"


@pytest.fixture()
def editor(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True

    import genesis._config_overlay as overlay_mod
    import genesis.dashboard.routes.config as config_mod

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    user_dir = tmp_path / "user_config"
    user_dir.mkdir()
    monkeypatch.setattr(config_mod, "_CONFIG_DIR", config_dir)
    monkeypatch.setattr(overlay_mod, "_user_config_dir", lambda: user_dir)
    monkeypatch.delenv("GENESIS_AUTONOMOUS_CLI_APPROVAL_ENABLED", raising=False)
    events = []

    async def _disabled():
        events.append("disabled")

    async def _resolved(actor):
        events.append(f"resolved:{actor}")

    monkeypatch.setattr(config_mod, "_notify_gate_disabled", _disabled)
    monkeypatch.setattr(config_mod, "_resolve_gate_disable_alert", _resolved)
    (config_dir / BASE).write_text("manual_approval_required: true\nreask_interval_hours: 24\n")
    return app.test_client(), config_dir, user_dir, events


def _put(client, name, content, **extra):
    return client.put(f"/api/genesis/config-files/{name}", json={"content": content, **extra})


@pytest.mark.parametrize("off", ["false", "0", "null", "''", "no"])
def test_turning_the_gate_off_needs_confirmation(editor, off):
    client, config_dir, _, events = editor
    before = (config_dir / BASE).read_text()
    resp = _put(client, BASE, f"manual_approval_required: {off}\nreask_interval_hours: 24\n")
    assert resp.status_code == 409
    assert "approval" in resp.get_json()["details"]
    assert (config_dir / BASE).read_text() == before  # nothing written
    assert events == []


def test_a_confirmed_disable_is_written_and_announced(editor):
    client, config_dir, _, events = editor
    content = "manual_approval_required: false\n"
    resp = _put(client, BASE, content, confirm_disable_approval_gate=True)
    assert resp.status_code == 200
    assert (config_dir / BASE).read_text() == content
    assert events == ["disabled"]


def test_only_a_real_true_confirms(editor):
    client, _, _, _ = editor
    resp = _put(
        client, BASE, "manual_approval_required: false\n", confirm_disable_approval_gate="true"
    )
    assert resp.status_code == 409


def test_the_overlay_the_gate_reads_is_checked_too(editor):
    client, config_dir, _, _ = editor
    (config_dir / LOCAL).write_text("reask_interval_hours: 12\n")
    resp = _put(client, LOCAL, "manual_approval_required: false\n")
    assert resp.status_code == 409


def test_an_overlay_keeping_the_gate_on_lets_the_base_change(editor):
    """The gate's effective value is what counts: base off, overlay on, still on."""
    client, config_dir, user_dir, events = editor
    (user_dir / LOCAL).write_text("manual_approval_required: true\n")
    resp = _put(client, BASE, "manual_approval_required: false\n")
    assert resp.status_code == 200
    assert events == []


def test_the_fallback_overlay_is_judged_as_if_in_force(editor):
    """With a user overlay present the repo sibling is not read, but the gate
    falls back to it if the user overlay goes: a latent disable is asked for too."""
    client, config_dir, user_dir, events = editor
    (user_dir / LOCAL).write_text("reask_interval_hours: 6\n")
    (config_dir / LOCAL).write_text("reask_interval_hours: 12\n")
    resp = _put(client, LOCAL, "manual_approval_required: false\n")
    assert resp.status_code == 409
    resp = _put(client, LOCAL, "reask_interval_hours: 3\n")
    assert resp.status_code == 200
    assert events == []


def test_an_undecodable_overlay_does_not_block_saves(editor):
    """The loader ignores an overlay it cannot decode; so does the check."""
    client, config_dir, _, _ = editor
    (config_dir / LOCAL).write_bytes(b"manual_approval_required: \xff\n")
    resp = _put(client, BASE, "manual_approval_required: true\nreask_interval_hours: 6\n")
    assert resp.status_code == 200


def test_a_rewritten_gate_file_keeps_its_mode(editor):
    client, config_dir, _, _ = editor
    (config_dir / BASE).chmod(0o644)
    assert _put(client, BASE, "manual_approval_required: true\n").status_code == 200
    assert (config_dir / BASE).stat().st_mode & 0o777 == 0o644


def test_a_gate_already_off_stays_quiet(editor):
    client, config_dir, _, events = editor
    (config_dir / BASE).write_text("manual_approval_required: false\n")
    resp = _put(client, BASE, "manual_approval_required: false\nreask_interval_hours: 6\n")
    assert resp.status_code == 200
    assert events == []


def test_turning_the_gate_back_on_resolves_the_alert(editor):
    client, config_dir, _, events = editor
    (config_dir / BASE).write_text("manual_approval_required: false\n")
    resp = _put(client, BASE, "manual_approval_required: true\n")
    assert resp.status_code == 200
    assert events == ["resolved:user via dashboard config editor"]


def test_other_yaml_files_are_unaffected(editor):
    client, config_dir, _, events = editor
    (config_dir / "outreach.yaml").write_text("a: 1\n")
    resp = _put(client, "outreach.yaml", "manual_approval_required: false\n")
    assert resp.status_code == 200
    assert events == []


# ── The check reads the gate exactly as the gate's own loader does ─────────

_BASES = [
    None,
    "",
    "null",
    "false",
    "0",
    "[]",
    "[1]",
    "[[manual_approval_required, false]]",
    "manual_approval_required: true",
    "manual_approval_required: false",
    "manual_approval_required: 0",
    "manual_approval_required: null",
    "x: 1",
    "{bad",
]
_OVERLAYS = [
    None,
    "",
    "null",
    "manual_approval_required: false",
    "manual_approval_required: true",
    "manual_approval_required: ''",
    "[]",
    "7",
    "{bad",
    "x: 2",
]


@pytest.mark.parametrize("in_user_dir", [True, False])
@pytest.mark.parametrize("env", [None, "0"])
def test_the_check_agrees_with_the_real_loader(tmp_path, monkeypatch, in_user_dir, env):
    """Every base x overlay x location x env default: the editor's reading of
    the gate equals load_autonomous_cli_policy's, so the two cannot drift."""
    import genesis._config_overlay as overlay_mod
    import genesis.dashboard.routes.config as config_mod
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    if env is None:
        monkeypatch.delenv("GENESIS_AUTONOMOUS_CLI_APPROVAL_ENABLED", raising=False)
    else:
        monkeypatch.setenv("GENESIS_AUTONOMOUS_CLI_APPROVAL_ENABLED", env)
    disagree = []
    for i, base in enumerate(_BASES):
        for j, local in enumerate(_OVERLAYS):
            config_dir = tmp_path / f"c{i}_{j}" / "config"
            user_dir = tmp_path / f"c{i}_{j}" / "user"
            config_dir.mkdir(parents=True)
            user_dir.mkdir()
            monkeypatch.setattr(overlay_mod, "_user_config_dir", lambda d=user_dir: d)
            base_path = config_dir / BASE
            if base is not None:
                base_path.write_text(base)
            if local is not None:
                (user_dir if in_user_dir else config_dir).joinpath(LOCAL).write_text(local)
            real = load_autonomous_cli_policy(base_path).manual_approval_required
            overlay = overlay_mod._resolve_overlay_path(base_path)
            ours = config_mod._gate_on(config_mod._text(base_path), config_mod._text(overlay))
            if real != ours:
                disagree.append((base, local, real, ours))
    assert disagree == []


@pytest.mark.parametrize("base", ["", "null", "false", "0", "[]"])
def test_an_emptied_base_then_an_overlay_off_is_caught(editor, base):
    """The reviewer's two-step: a falsy base keeps the overlay in force."""
    client, config_dir, _, events = editor
    (config_dir / LOCAL).write_text("reask_interval_hours: 12\n")
    assert _put(client, BASE, base).status_code == 200  # gate still on
    resp = _put(client, LOCAL, "manual_approval_required: false\n")
    assert resp.status_code == 409
    assert events == []


# ── The file browser never touches the gate's files ───────────────────────


@pytest.fixture()
def browser(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True

    import genesis._config_overlay as overlay_mod
    import genesis.autonomy.cli_policy as policy_mod
    import genesis.dashboard.routes.files as files_mod

    root = tmp_path / "genesis"
    config_dir = root / "config"
    user_dir = tmp_path / ".genesis" / "config"
    config_dir.mkdir(parents=True)
    user_dir.mkdir(parents=True)
    monkeypatch.setattr(files_mod, "_ALLOWED_ROOTS", [root, tmp_path / ".genesis"])
    monkeypatch.setattr(files_mod, "_auth_or_403", lambda: None)
    monkeypatch.setattr(policy_mod, "_CONFIG_PATH", config_dir / BASE)
    monkeypatch.setattr(overlay_mod, "_user_config_dir", lambda: user_dir)
    (config_dir / BASE).write_text("manual_approval_required: true\n")
    (user_dir / LOCAL).write_text("manual_approval_required: true\n")
    (config_dir / "other.yaml").write_text("a: 1\n")
    return app.test_client(), config_dir, user_dir


def test_the_browser_refuses_every_change_to_the_gate_files(browser):
    client, config_dir, user_dir = browser
    base, user_local, repo_local = config_dir / BASE, user_dir / LOCAL, config_dir / LOCAL
    for path in (base, user_local):
        resp = client.put(
            "/api/genesis/files/write",
            json={"path": str(path), "content": "manual_approval_required: false\n"},
        )
        assert resp.status_code == 403, path
        assert client.delete(f"/api/genesis/files/delete?path={path}").status_code == 403
        resp = client.post(
            "/api/genesis/files/rename", json={"path": str(path), "new_name": "x.yaml"}
        )
        assert resp.status_code == 403
    resp = client.post(
        "/api/genesis/files/create",
        json={"path": str(repo_local), "content": "manual_approval_required: false\n"},
    )
    assert resp.status_code == 403 and not repo_local.exists()
    # a directory holding a gate file is not renamed away
    resp = client.post(
        "/api/genesis/files/rename", json={"path": str(user_dir), "new_name": "moved"}
    )
    assert resp.status_code == 403
    # renaming another file onto a gate file's name is refused too
    resp = client.post(
        "/api/genesis/files/rename",
        json={"path": str(config_dir / "other.yaml"), "new_name": LOCAL},
    )
    assert resp.status_code == 403
    assert base.read_text() == user_local.read_text() == "manual_approval_required: true\n"


def test_the_browser_still_writes_other_config_files(browser):
    client, config_dir, _ = browser
    resp = client.put(
        "/api/genesis/files/write",
        json={"path": str(config_dir / "other.yaml"), "content": "a: 2\n"},
    )
    assert resp.status_code == 200
    assert (config_dir / "other.yaml").read_text() == "a: 2\n"
