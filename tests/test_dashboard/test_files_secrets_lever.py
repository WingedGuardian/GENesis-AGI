"""The file viewer's ``secrets.env`` lever (``file_viewer_secrets``).

Off by default: the install's secrets file is refused like every credential
file. On: that ONE file — the one ``genesis.env.secrets_path()`` names, after
resolving symlinks — is listed, readable and writable through the viewer, and
nothing else changes. Every other credential name stays refused, a
``secrets.env`` anywhere else stays refused, and download, rename and delete
stay refused for the file itself.
"""

from __future__ import annotations

import logging
import stat

import pytest
from flask import Flask

import genesis.dashboard.file_viewer_secrets_config as lever
import genesis.dashboard.routes.files as files_mod
from genesis.dashboard.api import blueprint
from genesis.mcp.health.settings import _DOMAIN_REGISTRY, _DOMAIN_VALIDATORS

_BASE = "/api/genesis/files"
_CONTENT = "API_KEY=pretend\n"


@pytest.fixture()
def root(tmp_path, monkeypatch):
    """An allowed root holding the install's secrets file at 0600."""
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(files_mod, "_ALLOWED_ROOTS", [root])
    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: tmp_path / "db_area" / "genesis.db")
    secrets = root / "secrets.env"
    secrets.write_text(_CONTENT)
    secrets.chmod(0o600)
    monkeypatch.setattr("genesis.env.secrets_path", lambda: secrets)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    monkeypatch.delenv("GENESIS_FILE_VIEWER_SECRETS_DISABLED", raising=False)
    # The operator proved who they are; one test below withdraws this.
    monkeypatch.setattr(files_mod, "has_verified_credential", lambda: True)
    # The lever reads a tmp base file, never the repo's or an install overlay.
    monkeypatch.setattr(lever, "_base_path", lambda: tmp_path / "file_viewer_secrets.yaml")
    return root


def _set_lever(root, text: str) -> None:
    (root.parent / "file_viewer_secrets.yaml").write_text(text)


@pytest.fixture()
def client():
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    return app.test_client()


def _listed(client, directory) -> set[str]:
    resp = client.get(_BASE, query_string={"path": str(directory)})
    assert resp.status_code == 200
    return {e["name"] for e in resp.get_json()["entries"]}


def _read(client, path):
    return client.get(f"{_BASE}/read", query_string={"path": str(path)})


def _write(client, path, content="API_KEY=changed\n"):
    return client.put(f"{_BASE}/write", json={"path": str(path), "content": content})


# ── Off (the shipped default) ────────────────────────────────────────


def test_shipped_config_is_off():
    assert lever.DEFAULTS["mode"] == "off"
    real = lever.repo_root() / "config" / "file_viewer_secrets.yaml"
    import yaml

    assert yaml.safe_load(real.read_text())["mode"] == "off"


def test_off_by_default_refuses_list_read_write(client, root):
    # No config file at all: DEFAULTS apply.
    assert lever.effective_mode() == "off"
    assert "secrets.env" not in _listed(client, root)
    assert _read(client, root / "secrets.env").status_code == 403
    assert _write(client, root / "secrets.env").status_code == 403
    assert (root / "secrets.env").read_text() == _CONTENT


@pytest.mark.parametrize(
    "text",
    [
        "mode: on\n",  # unquoted: YAML boolean True, not the string "on"
        'mode: "yes"\n',
        "mode: [on]\n",
        'enabled: "true"\nmode: "on"\n',  # non-boolean master switch
        'enabled: false\nmode: "on"\n',
        "::: not yaml :::\n",
    ],
)
def test_a_bad_value_degrades_to_off(client, root, text):
    _set_lever(root, text)
    assert lever.effective_mode() == "off"
    assert _read(client, root / "secrets.env").status_code == 403


def test_env_kill_switch_forces_off(client, root, monkeypatch):
    _set_lever(root, 'mode: "on"\n')
    monkeypatch.setenv("GENESIS_FILE_VIEWER_SECRETS_DISABLED", "1")
    assert _read(client, root / "secrets.env").status_code == 403


# ── On ───────────────────────────────────────────────────────────────


def test_on_lists_reads_and_writes_the_install_file(client, root, caplog):
    _set_lever(root, 'mode: "on"\n')
    secrets = root / "secrets.env"
    assert "secrets.env" in _listed(client, root)

    with caplog.at_level(logging.WARNING, logger=files_mod.logger.name):
        resp = _read(client, secrets)
        assert resp.status_code == 200
        assert resp.get_json()["content"] == _CONTENT
        assert _write(client, secrets).status_code == 200
    assert secrets.read_text() == "API_KEY=changed\n"

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("secrets file read" in m and str(secrets) in m for m in warnings)
    assert any("secrets file written" in m and str(secrets) in m for m in warnings)
    # Path only — never the contents.
    assert not any("pretend" in m or "changed" in m for m in warnings)


def test_write_keeps_the_file_mode(client, root):
    _set_lever(root, 'mode: "on"\n')
    secrets = root / "secrets.env"
    assert _write(client, secrets).status_code == 200
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600
    # No temp file left beside it.
    assert sorted(p.name for p in root.iterdir()) == ["secrets.env"]


def test_on_without_a_proven_operator_stays_refused(client, root, monkeypatch):
    """A passwordless install cannot prove an operator, so the lever is inert."""
    _set_lever(root, 'mode: "on"\n')
    monkeypatch.setattr(files_mod, "has_verified_credential", lambda: False)
    assert "secrets.env" not in _listed(client, root)
    assert _read(client, root / "secrets.env").status_code == 403
    assert _write(client, root / "secrets.env").status_code == 403


@pytest.mark.parametrize(
    "name", [".env", "credentials.json", "service-account.json", "my-secret.txt", "app.env"]
)
def test_on_other_credential_names_stay_refused(client, root, name):
    _set_lever(root, 'mode: "on"\n')
    other = root / name
    other.write_text("x")
    assert _read(client, other).status_code == 403
    assert _write(client, other).status_code == 403


def test_on_a_secrets_env_elsewhere_stays_refused(client, root):
    _set_lever(root, 'mode: "on"\n')
    sub = root / "sub"
    sub.mkdir()
    elsewhere = sub / "secrets.env"
    elsewhere.write_text("x")
    assert "secrets.env" not in _listed(client, sub)
    assert _read(client, elsewhere).status_code == 403
    assert _write(client, elsewhere).status_code == 403


@pytest.mark.parametrize("points_at_real", [False, True])
def test_on_a_symlink_named_secrets_env_stays_refused(client, root, points_at_real):
    _set_lever(root, 'mode: "on"\n')
    sub = root / "sub"
    sub.mkdir()
    # The real file, or ANOTHER secrets.env (a copy in a different directory).
    if points_at_real:
        target = root / "secrets.env"
    else:
        (root / "other").mkdir()
        target = root / "other" / "secrets.env"
        target.write_text("x")
    link = sub / "secrets.env"
    link.symlink_to(target)
    assert "secrets.env" not in _listed(client, sub)
    assert _read(client, link).status_code == 403
    assert _write(client, link).status_code == 403
    assert (root / "secrets.env").read_text() == _CONTENT


def test_on_the_install_file_outside_the_allowed_roots_stays_refused(
    client, root, tmp_path, monkeypatch
):
    _set_lever(root, 'mode: "on"\n')
    outside = tmp_path / "outside" / "secrets.env"
    outside.parent.mkdir()
    outside.write_text("x")
    monkeypatch.setattr("genesis.env.secrets_path", lambda: outside)
    assert _read(client, outside).status_code == 403


def test_on_download_rename_delete_create_stay_refused(client, root):
    _set_lever(root, 'mode: "on"\n')
    path = str(root / "secrets.env")
    assert client.get(f"{_BASE}/download", query_string={"path": path}).status_code == 403
    assert (
        client.post(f"{_BASE}/rename", json={"path": path, "new_name": "x.txt"}).status_code == 403
    )
    assert client.delete(f"{_BASE}/delete", query_string={"path": path}).status_code == 403
    (root / "secrets.env").unlink()
    assert client.post(f"{_BASE}/create", json={"path": path, "content": "x"}).status_code == 403


# ── Settings domain ─────────────────────────────────────────────────


def test_settings_domain_registered_and_validated():
    dom = _DOMAIN_REGISTRY["file_viewer_secrets"]
    assert dom.config_filename == "file_viewer_secrets.yaml"
    assert dom.readonly is False and dom.needs_restart is False
    validate = _DOMAIN_VALIDATORS["file_viewer_secrets"]
    assert validate({"mode": "on"}) == []
    assert validate({"mode": "off", "enabled": True}) == []
    assert validate({"mode": True}) != []
    assert validate({"enabled": "true"}) != []
    assert validate({"bogus": 1}) != []


def test_locate_vocabulary_is_unchanged():
    """The lever is gated in files.py; the shared vocabulary ``locate`` uses
    still names secrets.env a credential."""
    from genesis.security.credential_names import (
        CREDENTIAL_FILE_NAMES,
        is_credential_component,
        names_a_secret,
    )

    assert "secrets.env" in CREDENTIAL_FILE_NAMES
    assert is_credential_component("secrets.env")
    assert names_a_secret("secrets.env")
    assert files_mod._BLOCKED_NAMES is CREDENTIAL_FILE_NAMES


# ── Real credential predicate (no stub) ─────────────────────────────


@pytest.fixture()
def real_auth(root, tmp_path, monkeypatch):
    """Undo the fixture's stub: ``has_verified_credential`` is the real one,
    the internal bearer lives in tmp_path, and the lever is on."""
    import genesis.dashboard.auth as auth_mod

    monkeypatch.setattr(files_mod, "has_verified_credential", auth_mod.has_verified_credential)
    monkeypatch.delenv("GENESIS_DASHBOARD_API_AUTH", raising=False)
    monkeypatch.setattr("genesis.env.internal_api_token_path", lambda: tmp_path / "internal_api_token")
    monkeypatch.setattr(auth_mod, "_internal_token_cache", None)
    _set_lever(root, 'mode: "on"\n')
    app = Flask(__name__)
    app.secret_key = "test-secret-key"
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    return auth_mod, app.test_client()


def test_bearer_alone_with_a_password_set_is_refused(real_auth, root, monkeypatch):
    """The internal bearer passes the route gate but never proves the operator."""
    auth_mod, client = real_auth
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    headers = {"Authorization": f"Bearer {auth_mod.get_or_create_internal_api_token()}"}
    secrets = root / "secrets.env"

    listed = client.get(_BASE, query_string={"path": str(root)}, headers=headers)
    assert listed.status_code == 200
    assert "secrets.env" not in {e["name"] for e in listed.get_json()["entries"]}
    assert client.get(f"{_BASE}/read", query_string={"path": str(secrets)}, headers=headers).status_code == 403
    resp = client.put(f"{_BASE}/write", json={"path": str(secrets), "content": "A=b\n"}, headers=headers)
    assert resp.status_code == 403
    assert secrets.read_text() == _CONTENT


def test_a_signed_in_session_with_a_password_set_reads_it(real_auth, root, monkeypatch):
    """Positive control for the test above: the real predicate does open it."""
    _, client = real_auth
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    resp = _read(client, root / "secrets.env")
    assert resp.status_code == 200
    assert resp.get_json()["content"] == _CONTENT


def test_a_passwordless_install_exposes_nothing(real_auth, root, monkeypatch):
    _, client = real_auth
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    with client.session_transaction() as sess:
        sess["authenticated"] = True  # even a stale cookie proves nothing here
    assert "secrets.env" not in _listed(client, root)
    assert _read(client, root / "secrets.env").status_code == 403
    assert _write(client, root / "secrets.env").status_code == 403
    assert (root / "secrets.env").read_text() == _CONTENT


# ── Spellings and placements ────────────────────────────────────────


def test_a_symlinked_directory_spelling_is_refused(client, root):
    """``<root>/alias/secrets.env`` with ``alias -> <root>``: the same file, but
    not its configured or resolved spelling, so it stays refused."""
    _set_lever(root, 'mode: "on"\n')
    (root / "alias").symlink_to(root, target_is_directory=True)
    spelled = root / "alias" / "secrets.env"
    assert _read(client, spelled).status_code == 403
    assert _write(client, spelled).status_code == 403
    assert (root / "secrets.env").read_text() == _CONTENT


def test_a_lexical_dotdot_spelling_still_reaches_only_the_configured_file(client, root):
    """The spelled-path check is lexical (docstring, N2): ``lnk/../secrets.env``
    normalises to the configured spelling and passes. The resolved-path pin is
    what guarantees it is still the one configured file."""
    _set_lever(root, 'mode: "on"\n')
    (root / "d").mkdir()
    (root / "lnk").symlink_to(root / "d", target_is_directory=True)
    resp = _read(client, f"{root}/lnk/../secrets.env")
    assert resp.status_code == 200
    assert resp.get_json()["content"] == _CONTENT


def test_the_configured_file_inside_a_trash_is_refused(client, root, monkeypatch):
    _set_lever(root, 'mode: "on"\n')
    trash = root / "trash"
    trash.mkdir()
    trashed = trash / "secrets.env"
    trashed.write_text(_CONTENT)
    monkeypatch.setattr("genesis.env.secrets_path", lambda: trashed)
    monkeypatch.setattr(files_mod, "_trash_stores", lambda: (trash.resolve(),))
    assert _read(client, trashed).status_code == 403
    assert _write(client, trashed).status_code == 403
    assert trashed.read_text() == _CONTENT


def test_the_configured_file_under_a_credential_named_parent_is_refused(client, root, monkeypatch):
    _set_lever(root, 'mode: "on"\n')
    parent = root / "api-token"
    assert files_mod._is_credential_component(parent.name)
    parent.mkdir()
    nested = parent / "secrets.env"
    nested.write_text(_CONTENT)
    monkeypatch.setattr("genesis.env.secrets_path", lambda: nested)
    assert _read(client, nested).status_code == 403
    assert _write(client, nested).status_code == 403
    assert nested.read_text() == _CONTENT


@pytest.mark.parametrize("name", ["file_viewer_secrets.yaml", "file_viewer_secrets.local.yaml"])
def test_the_viewer_cannot_open_the_levers_own_config(client, root, name):
    """N7, pinned: the lever's own config files name a secret, so the viewer
    refuses them and cannot be used to switch its own lever on."""
    _set_lever(root, 'mode: "on"\n')
    cfg = root / name
    cfg.write_text('mode: "off"\n')
    # (The listing shows the name, as it always has for *secret* paths; what
    # matters is that nothing opens or changes it.)
    assert _read(client, cfg).status_code == 403
    assert _write(client, cfg, 'mode: "on"\n').status_code == 403
    assert cfg.read_text() == 'mode: "off"\n'


# ── The write itself ────────────────────────────────────────────────


def test_a_failed_replace_leaves_the_original_and_no_temp(client, root, monkeypatch):
    _set_lever(root, 'mode: "on"\n')

    def boom(*_a, **_k):
        raise OSError("replace failed")

    monkeypatch.setattr(files_mod.os, "replace", boom)
    assert _write(client, root / "secrets.env").status_code == 500
    assert (root / "secrets.env").read_text() == _CONTENT
    assert sorted(p.name for p in root.iterdir()) == ["secrets.env"]


def test_the_temp_name_is_git_ignored(client, root, monkeypatch):
    """M1: a temp a killed write leaves behind must match ``secrets.env.*``."""
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path

    if shutil.which("git") is None:
        pytest.skip("git not installed")
    _set_lever(root, 'mode: "on"\n')
    names: list[str] = []
    real_mkstemp = tempfile.mkstemp

    def spy(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        names.append(Path(path).name)
        return fd, path

    monkeypatch.setattr(files_mod.tempfile, "mkstemp", spy)
    assert _write(client, root / "secrets.env").status_code == 200
    assert len(names) == 1 and names[0].startswith("secrets.env.genesis-viewer.") and names[0].endswith(".tmp")
    repo = Path(__file__).resolve().parents[2]
    ignored = subprocess.run(
        ["git", "-C", str(repo), "check-ignore", "-q", names[0]], check=False
    )
    assert ignored.returncode == 0, f"{names[0]} is not git-ignored"


def test_a_write_sweeps_only_our_stale_temps(client, root):
    import os
    import time

    _set_lever(root, 'mode: "on"\n')
    old = time.time() - 3600
    stale = root / "secrets.env.genesis-viewer.abcd1234.tmp"
    fresh = root / "secrets.env.genesis-viewer.efgh5678.tmp"
    foreign = root / "secrets.env.backup.tmp"  # not an mkstemp name
    other = root / "secrets.env.pre-bak"
    # An owner's own backup whose middle happens to be 8 mkstemp-alphabet
    # characters: without the module's tag it is not ours and must survive.
    owner_backup = root / "secrets.env.original.tmp"
    for p in (stale, fresh, foreign, other, owner_backup):
        p.write_text("x")
    for p in (stale, foreign, other, owner_backup):
        os.utime(p, (old, old))
    target = root / "elsewhere.txt"
    target.write_text("x")
    link = root / "secrets.env.genesis-viewer.zzzz9999.tmp"
    link.symlink_to(target)
    os.utime(link, (old, old), follow_symlinks=False)

    assert _write(client, root / "secrets.env").status_code == 200
    assert not stale.exists()
    assert fresh.exists() and foreign.exists() and other.exists()
    assert owner_backup.exists()
    assert link.is_symlink() and target.exists()


def test_the_sweep_leaves_a_stale_temp_another_user_owns(client, root, monkeypatch):
    """A tagged, stale temp owned by neither this process's user nor the
    target's owner is not ours."""
    import os
    import time

    _set_lever(root, 'mode: "on"\n')
    old = time.time() - 3600
    stale = root / "secrets.env.genesis-viewer.abcd1234.tmp"
    stale.write_text("x")
    os.utime(stale, (old, old))
    real_stat = os.stat
    other_uid = real_stat(stale).st_uid + 1
    target = root / "secrets.env"

    def stat_as_other_owner(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if os.fspath(path) == os.fspath(target):
            fields = list(result)
            fields[4] = other_uid + 1  # st_uid
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(files_mod.os, "geteuid", lambda: other_uid)
    monkeypatch.setattr(files_mod.os, "stat", stat_as_other_owner)

    # The sweep itself, as a write runs it. (A full write here would now be
    # refused: the faked owner cannot be given to the new copy.)
    files_mod._sweep_stale_temps(target)
    assert stale.exists()


def test_write_keeps_a_group_mode_without_a_path_chmod(client, root, monkeypatch):
    """N1: the mode is set on the open descriptor; nothing chmods by path."""
    import os

    _set_lever(root, 'mode: "on"\n')
    secrets = root / "secrets.env"
    secrets.chmod(0o640)

    def no_path_chmod(*_a, **_k):
        raise AssertionError("os.chmod by path was called")

    monkeypatch.setattr(os, "chmod", no_path_chmod)
    assert _write(client, secrets).status_code == 200
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o640
    assert secrets.read_text() == "API_KEY=changed\n"


@pytest.mark.parametrize(
    "content", ["", "   \n", "# only a comment\n", "no equals sign here\n", "A=b\x00\n"]
)
def test_invalid_content_is_refused_with_422(client, root, content):
    _set_lever(root, 'mode: "on"\n')
    resp = _write(client, root / "secrets.env", content)
    assert resp.status_code == 422
    error = resp.get_json()["error"]
    assert "pretend" not in error and "API_KEY" not in error
    assert (root / "secrets.env").read_text() == _CONTENT
    assert sorted(p.name for p in root.iterdir()) == ["secrets.env"]


def test_write_logs_its_outcome_with_the_remote_address(client, root, caplog):
    _set_lever(root, 'mode: "on"\n')
    with caplog.at_level(logging.WARNING, logger=files_mod.logger.name):
        assert _write(client, root / "secrets.env").status_code == 200
        assert _write(client, root / "secrets.env", "").status_code == 422
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("secrets file written" in m and "remote 127.0.0.1" in m for m in messages)
    assert any("write refused" in m and "remote 127.0.0.1" in m for m in messages)
    assert not any("changed" in m or "pretend" in m for m in messages)


# ── Read responses are never cached ─────────────────────────────────


def test_read_responses_carry_no_store(client, root):
    _set_lever(root, 'mode: "on"\n')
    (root / "notes.md").write_text("hello")
    for path in (root / "secrets.env", root / "notes.md"):
        resp = _read(client, path)
        assert resp.status_code == 200
        assert resp.headers["Cache-Control"] == "no-store"
        assert resp.headers["Pragma"] == "no-cache"
    _set_lever(root, 'mode: "off"\n')
    refused = _read(client, root / "secrets.env")
    assert refused.status_code == 403
    assert refused.headers["Cache-Control"] == "no-store"


# ── Turning it on: owner-attended only, and announced ───────────────


@pytest.fixture()
def settings_dirs(tmp_path, monkeypatch):
    """Settings reads/writes in tmp, attended by default, alerts recorded."""
    from unittest.mock import AsyncMock

    import genesis.mcp.health.settings as settings_mod

    cfg = tmp_path / "settings_cfg"
    cfg.mkdir()
    monkeypatch.setattr(settings_mod, "_CONFIG_DIR", cfg)
    monkeypatch.setattr(settings_mod, "_USER_CONFIG_DIR", cfg)
    # The runtime's strict loader reads the same files the writers write, as
    # it does on an install (base in config/, overlay in the user config dir).
    monkeypatch.setattr(lever, "_base_path", lambda: cfg / "file_viewer_secrets.yaml")
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: cfg)
    monkeypatch.delenv("GENESIS_FILE_VIEWER_SECRETS_DISABLED", raising=False)
    monkeypatch.delenv("GENESIS_CC_SESSION", raising=False)
    monkeypatch.delenv("GENESIS_SESSION_SUPERVISED", raising=False)
    alert, resolve = AsyncMock(), AsyncMock()
    monkeypatch.setattr(settings_mod, "write_file_viewer_secrets_alert", alert)
    monkeypatch.setattr(settings_mod, "resolve_file_viewer_secrets_alert", resolve)
    return settings_mod, cfg, alert, resolve


@pytest.mark.asyncio
async def test_a_dispatched_session_cannot_turn_it_on(settings_dirs, monkeypatch):
    settings_mod, cfg, alert, _ = settings_dirs
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    result = await settings_mod._impl_settings_update("file_viewer_secrets", {"mode": "on"})
    assert "owner-attended" in result.get("error", "")
    assert not (cfg / "file_viewer_secrets.local.yaml").exists()
    alert.assert_not_awaited()

    # Turning it off is always allowed.
    off = await settings_mod._impl_settings_update("file_viewer_secrets", {"mode": "off"})
    assert off.get("status") == "applied"


@pytest.mark.asyncio
async def test_a_dispatched_session_cannot_reenable_via_the_master_switch(settings_dirs, monkeypatch):
    """mode is already "on" with enabled false: flipping enabled true turns it on."""
    settings_mod, cfg, _, _ = settings_dirs
    (cfg / "file_viewer_secrets.local.yaml").write_text('enabled: false\nmode: "on"\n')
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    result = await settings_mod._impl_settings_update("file_viewer_secrets", {"enabled": True})
    assert "error" in result
    off = await settings_mod._impl_settings_update("file_viewer_secrets", {"enabled": False})
    assert off.get("status") == "applied"


@pytest.mark.asyncio
async def test_an_attended_enable_is_announced_and_off_resolves_it(settings_dirs, monkeypatch):
    settings_mod, _, alert, resolve = settings_dirs
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    monkeypatch.setenv("GENESIS_SESSION_SUPERVISED", "1")
    on = await settings_mod._impl_settings_update("file_viewer_secrets", {"mode": "on"})
    assert on.get("status") == "applied" and "warning" in on
    alert.assert_awaited_once()
    # Off -> on ends the previous period before raising the new one.
    assert resolve.await_count == 1
    # Re-asserting on is no new transition: no second alert, nothing ended.
    await settings_mod._impl_settings_update("file_viewer_secrets", {"mode": "on"})
    alert.assert_awaited_once()
    assert resolve.await_count == 1
    await settings_mod._impl_settings_update("file_viewer_secrets", {"mode": "off"})
    assert resolve.await_count == 2


@pytest.fixture()
def put_client(tmp_path, monkeypatch):
    """A client with sessions, a password set and a tmp internal bearer."""
    import genesis.dashboard.auth as auth_mod

    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.delenv("GENESIS_DASHBOARD_API_AUTH", raising=False)
    monkeypatch.setattr("genesis.env.internal_api_token_path", lambda: tmp_path / "internal_api_token")
    monkeypatch.setattr(auth_mod, "_internal_token_cache", None)
    app = Flask(__name__)
    app.secret_key = "test-secret-key"
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    bearer = {"Authorization": f"Bearer {auth_mod.get_or_create_internal_api_token()}"}
    return app.test_client(), bearer


_PUT = "/api/genesis/settings/file_viewer_secrets"


def test_the_dashboard_put_refuses_an_enable_by_bearer_alone(settings_dirs, put_client):
    _, cfg, alert, _ = settings_dirs
    client, bearer = put_client
    resp = client.put(_PUT, json={"mode": "on"}, headers=bearer)
    assert resp.status_code == 403
    assert "signed-in" in resp.get_json()["error"]
    assert not (cfg / "file_viewer_secrets.local.yaml").exists()
    alert.assert_not_awaited()


def test_the_dashboard_put_refuses_a_master_switch_reenable_by_bearer(settings_dirs, put_client):
    _, cfg, alert, _ = settings_dirs
    client, bearer = put_client
    (cfg / "file_viewer_secrets.local.yaml").write_text('enabled: false\nmode: "on"\n')
    assert client.put(_PUT, json={"enabled": True}, headers=bearer).status_code == 403
    alert.assert_not_awaited()


def test_the_dashboard_put_lets_a_verified_session_enable_and_announces_it(settings_dirs, put_client):
    _, cfg, alert, _ = settings_dirs
    client, _ = put_client
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    resp = client.put(_PUT, json={"mode": "on"})
    assert resp.status_code == 200
    assert resp.get_json()["config"]["mode"] == "on"
    alert.assert_awaited_once()


def test_the_dashboard_put_lets_a_bearer_disable(settings_dirs, put_client):
    _, cfg, alert, resolve = settings_dirs
    client, bearer = put_client
    (cfg / "file_viewer_secrets.local.yaml").write_text('mode: "on"\n')
    resp = client.put(_PUT, json={"mode": "off"}, headers=bearer)
    assert resp.status_code == 200
    assert resp.get_json()["config"]["mode"] == "off"
    resolve.assert_awaited_once()
    alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_enable_alert_is_a_critical_observation(tmp_path, monkeypatch):
    """The real writer: a critical observation the critical-observations job pages."""
    import aiosqlite

    import genesis.mcp.health.settings as settings_mod

    db_path = tmp_path / "genesis.db"
    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: db_path)
    created: list[dict] = []

    async def fake_create(_db, **kwargs):
        created.append(kwargs)

    monkeypatch.setattr("genesis.db.crud.observations.create", fake_create)
    async with aiosqlite.connect(str(db_path)):
        pass
    await settings_mod.write_file_viewer_secrets_alert("user via test")
    assert len(created) == 1
    assert created[0]["priority"] == "critical"
    assert created[0]["source"] == "file_viewer_secrets_guard"


# ── Extended attributes and ACLs survive the replace (N3) ───────────


def test_a_user_xattr_survives_the_write(client, root):
    import errno
    import os

    _set_lever(root, 'mode: "on"\n')
    secrets = root / "secrets.env"
    try:
        os.setxattr(secrets, "user.genesis_test", b"kept")
    except (AttributeError, OSError) as exc:
        if isinstance(exc, AttributeError) or exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM):
            pytest.skip(f"filesystem at {root} does not support user xattrs: {exc}")
        raise
    assert _write(client, secrets).status_code == 200
    assert secrets.read_text() == "API_KEY=changed\n"
    assert os.getxattr(secrets, "user.genesis_test") == b"kept"


def test_an_acl_that_cannot_be_kept_refuses_the_write(client, root, monkeypatch):
    """Dropping an ACL could widen access (its mask becomes plain group bits),
    so a failed ACL copy refuses the write and leaves the original."""
    import errno

    _set_lever(root, 'mode: "on"\n')
    monkeypatch.setattr(files_mod.os, "listxattr", lambda _p: [files_mod._ACL_XATTR], raising=False)
    monkeypatch.setattr(files_mod.os, "getxattr", lambda _p, _n: b"acl-bytes", raising=False)

    def refuse(_fd, _name, _value):
        raise OSError(errno.EOPNOTSUPP, "not supported")

    monkeypatch.setattr(files_mod.os, "setxattr", refuse, raising=False)
    resp = _write(client, root / "secrets.env")
    assert resp.status_code == 500
    assert "ACL" in resp.get_json()["error"]
    assert (root / "secrets.env").read_text() == _CONTENT
    assert sorted(p.name for p in root.iterdir()) == ["secrets.env"]


def test_an_attribute_the_filesystem_cannot_carry_is_skipped(client, root, monkeypatch):
    import errno

    _set_lever(root, 'mode: "on"\n')
    monkeypatch.setattr(files_mod.os, "listxattr", lambda _p: ["security.selinux"], raising=False)
    monkeypatch.setattr(files_mod.os, "getxattr", lambda _p, _n: b"ctx", raising=False)

    def refuse(_fd, _name, _value):
        raise OSError(errno.EPERM, "not permitted")

    monkeypatch.setattr(files_mod.os, "setxattr", refuse, raising=False)
    assert _write(client, root / "secrets.env").status_code == 200
    assert (root / "secrets.env").read_text() == "API_KEY=changed\n"


# ── Unencodable content is a clean 400 for every write (N8) ─────────


_LONE_SURROGATE = "A=\ud800\n"


def test_a_lone_surrogate_write_is_a_clean_400(client, root):
    notes = root / "notes.md"
    notes.write_text("hello")
    resp = _write(client, notes, _LONE_SURROGATE)
    assert resp.status_code == 400
    assert "UTF-8" in resp.get_json()["error"]
    assert notes.read_text() == "hello"


def test_a_lone_surrogate_secrets_write_is_a_clean_400(client, root):
    _set_lever(root, 'mode: "on"\n')
    resp = _write(client, root / "secrets.env", _LONE_SURROGATE)
    assert resp.status_code == 400
    assert (root / "secrets.env").read_text() == _CONTENT


def test_a_lone_surrogate_create_is_a_clean_400_and_creates_nothing(client, root):
    new = root / "new.md"
    resp = client.post(f"{_BASE}/create", json={"path": str(new), "content": _LONE_SURROGATE})
    assert resp.status_code == 400
    assert not new.exists()


# ── Replace refusals: read-only file, hard link (review LOW L1, L2) ─


def test_a_read_only_secrets_file_is_not_replaced(client, root):
    import os

    if os.geteuid() == 0:
        pytest.skip("root ignores file permission bits")
    _set_lever(root, 'mode: "on"\n')
    secrets = root / "secrets.env"
    secrets.chmod(0o400)
    read = _read(client, secrets)
    assert read.status_code == 200 and read.get_json()["writable"] is False
    resp = _write(client, secrets)
    assert resp.status_code == 403
    assert "read-only" in resp.get_json()["error"]
    assert "pretend" not in resp.get_json()["error"]
    assert secrets.read_text() == _CONTENT
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o400


def test_a_hard_linked_secrets_file_is_not_replaced(client, root):
    import os

    _set_lever(root, 'mode: "on"\n')
    secrets = root / "secrets.env"
    other = root / "hardlink-copy"
    os.link(secrets, other)
    read = _read(client, secrets)
    assert read.status_code == 200 and read.get_json()["writable"] is False
    resp = _write(client, secrets)
    assert resp.status_code == 409
    assert "hard link" in resp.get_json()["error"]
    assert secrets.read_text() == _CONTENT and other.read_text() == _CONTENT
    assert os.stat(secrets).st_ino == os.stat(other).st_ino


def test_a_normal_secrets_file_reads_as_writable(client, root):
    _set_lever(root, 'mode: "on"\n')
    assert _read(client, root / "secrets.env").get_json()["writable"] is True


# ── Startup sweep, independent of the setting (review LOW L3) ───────


def test_registering_the_routes_sweeps_stale_temps_with_the_setting_off(root):
    import os
    import time

    assert lever.effective_mode() == "off"
    old = time.time() - 3600
    stale = root / "secrets.env.genesis-viewer.abcd1234.tmp"
    fresh = root / "secrets.env.genesis-viewer.efgh5678.tmp"
    foreign = root / "secrets.env.backup.tmp"
    untagged = root / "secrets.env.abcd1234.tmp"  # an mkstemp shape, but not our tag
    for p in (stale, fresh, foreign, untagged):
        p.write_text("x")
    for p in (stale, foreign, untagged):
        os.utime(p, (old, old))
    target = root / "elsewhere.txt"
    target.write_text("x")
    link = root / "secrets.env.genesis-viewer.zzzz9999.tmp"
    link.symlink_to(target)
    os.utime(link, (old, old), follow_symlinks=False)

    app = Flask(__name__)
    app.register_blueprint(blueprint)  # record_once fires here, as at server start

    assert not stale.exists()
    assert fresh.exists() and foreign.exists() and untagged.exists()
    assert link.is_symlink() and target.exists()
    assert (root / "secrets.env").read_text() == _CONTENT


# ── Exact, case-sensitive basename (review LOW L4) ──────────────────


@pytest.mark.parametrize("name", ["SECRETS.ENV", "Secrets.env"])
def test_a_case_variant_configured_name_is_refused(client, root, monkeypatch, name):
    _set_lever(root, 'mode: "on"\n')
    variant = root / "sub" / name
    variant.parent.mkdir()
    variant.write_text(_CONTENT)
    monkeypatch.setattr("genesis.env.secrets_path", lambda: variant)
    assert _read(client, variant).status_code == 403
    assert _write(client, variant).status_code == 403
    assert variant.read_text() == _CONTENT


# ── Config editor cannot write the lever (review M1a) ──────────────


def test_the_config_editor_refuses_the_lever_config(client, tmp_path, monkeypatch):
    from genesis.dashboard.routes import config as config_routes

    cfg = tmp_path / "cfgdir"
    cfg.mkdir()
    lever_cfg = cfg / "file_viewer_secrets.yaml"
    lever_cfg.write_text('mode: "off"\n')
    other = cfg / "other_setting.yaml"
    other.write_text("a: 1\n")
    monkeypatch.setattr(config_routes, "_CONFIG_DIR", cfg)

    resp = client.put("/api/genesis/config-files/file_viewer_secrets.yaml", json={"content": 'mode: "on"\n'})
    assert resp.status_code == 404
    assert lever_cfg.read_text() == 'mode: "off"\n'
    # Positive control: an ordinary config in the same directory is still editable.
    ok = client.put("/api/genesis/config-files/other_setting.yaml", json={"content": "a: 2\n"})
    assert ok.status_code == 200 and other.read_text() == "a: 2\n"


def test_the_config_editor_refuses_the_lever_overlay_and_aliases(client, tmp_path, monkeypatch):
    """The lever's overlay outranks its base, and a symlink is judged by its
    target. Only the lever's overlay is refused: other read-only configs'
    overlays stay editable, as before."""
    from genesis.dashboard.routes import config as config_routes

    cfg = tmp_path / "cfgdir"
    cfg.mkdir()
    base = cfg / "file_viewer_secrets.yaml"
    base.write_text('mode: "off"\n')
    overlay = cfg / "file_viewer_secrets.local.yaml"
    overlay.write_text('mode: "off"\n')
    (cfg / "harmless.yaml").symlink_to(overlay)
    (cfg / "innocent.yaml").symlink_to(base)
    routing_overlay = cfg / "model_routing.local.yaml"
    routing_overlay.write_text("a: 1\n")
    other_overlay = cfg / "other_setting.local.yaml"
    other_overlay.write_text("a: 1\n")
    monkeypatch.setattr(config_routes, "_CONFIG_DIR", cfg)

    for name in ("file_viewer_secrets.local.yaml", "harmless.yaml", "innocent.yaml"):
        resp = client.put(f"/api/genesis/config-files/{name}", json={"content": 'mode: "on"\n'})
        assert resp.status_code == 404, name
    assert overlay.read_text() == 'mode: "off"\n' and base.read_text() == 'mode: "off"\n'
    # Positive controls: a read-only config's overlay and an ordinary overlay
    # both stay editable.
    for path in (routing_overlay, other_overlay):
        ok = client.put(f"/api/genesis/config-files/{path.name}", json={"content": "a: 2\n"})
        assert ok.status_code == 200, path.name
        assert path.read_text() == "a: 2\n"


def test_the_config_editor_refuses_autonomy_rules(client, tmp_path, monkeypatch):
    """readonly=True in the settings registry, so the editor refuses it too."""
    from genesis.dashboard.routes import config as config_routes

    cfg = tmp_path / "cfgdir"
    cfg.mkdir()
    rules = cfg / "autonomy_rules.yaml"
    rules.write_text("rules: []\n")
    monkeypatch.setattr(config_routes, "_CONFIG_DIR", cfg)
    resp = client.put("/api/genesis/config-files/autonomy_rules.yaml", json={"content": "rules: [x]\n"})
    assert resp.status_code == 404
    assert rules.read_text() == "rules: []\n"


# ── Alert follows the EFFECTIVE state (review M1b) ──────────────────


async def _open_lever_alerts(db) -> list:
    return await db.execute_fetchall(
        "SELECT id FROM observations WHERE source='file_viewer_secrets_guard' AND resolved = 0"
    )


@pytest.mark.asyncio
async def test_the_tick_raises_one_alert_while_on_and_resolves_when_off(db, root):
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    # Turned on by a hand edit: no settings writer ran.
    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    assert len(await _open_lever_alerts(db)) == 1
    rows = await db.execute_fetchall(
        "SELECT priority FROM observations WHERE source='file_viewer_secrets_guard'"
    )
    assert [r["priority"] for r in rows] == ["critical"]

    # Idempotent: further ticks add no rows.
    for _ in range(3):
        await _check_file_viewer_secrets_exposure(db)
    total = await db.execute_fetchall(
        "SELECT COUNT(*) AS n FROM observations WHERE source='file_viewer_secrets_guard'"
    )
    assert total[0]["n"] == 1

    _set_lever(root, 'mode: "off"\n')
    await _check_file_viewer_secrets_exposure(db)
    assert await _open_lever_alerts(db) == []


@pytest.mark.asyncio
async def test_the_tick_and_a_writer_share_one_alert(db, root):
    """A writer-side alert and the tick dedupe against each other."""
    import genesis.mcp.health.settings as settings_mod

    _set_lever(root, 'mode: "on"\n')
    await settings_mod.write_file_viewer_secrets_alert("user via test", db=db)
    await settings_mod.reconcile_file_viewer_secrets_alert(db)
    await settings_mod.write_file_viewer_secrets_alert("user via test", db=db)
    assert len(await _open_lever_alerts(db)) == 1


@pytest.mark.asyncio
async def test_the_tick_respects_the_kill_switch(db, root, monkeypatch):
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    assert len(await _open_lever_alerts(db)) == 1
    monkeypatch.setenv("GENESIS_FILE_VIEWER_SECRETS_DISABLED", "1")
    await _check_file_viewer_secrets_exposure(db)
    assert await _open_lever_alerts(db) == []


def test_the_awareness_tick_calls_the_exposure_check():
    import inspect

    from genesis.awareness.loop import AwarenessLoop

    assert "_check_file_viewer_secrets_exposure(self._db)" in inspect.getsource(AwarenessLoop._on_tick)


# ── L1: the dispatched refusal is judged under the write lock ───────


@pytest.mark.asyncio
async def test_the_dispatched_refusal_reads_state_under_the_lock(settings_dirs, monkeypatch):
    """The overlay changes while the caller waits for the lock: the refusal
    must judge the state read under it, not the one read before."""
    import contextlib

    settings_mod, cfg, _, _ = settings_dirs
    overlay = cfg / "file_viewer_secrets.local.yaml"
    overlay.write_text('enabled: true\nmode: "off"\n')
    monkeypatch.setenv("GENESIS_CC_SESSION", "1")
    real_lock = settings_mod._settings_write_lock

    @contextlib.asynccontextmanager
    async def lock_after_concurrent_write():
        # Another writer sets mode "on" (master off) before we get the lock.
        overlay.write_text('enabled: false\nmode: "on"\n')
        async with real_lock():
            yield

    monkeypatch.setattr(settings_mod, "_settings_write_lock", lock_after_concurrent_write)
    result = await settings_mod._impl_settings_update("file_viewer_secrets", {"enabled": True})
    assert "owner-attended" in result.get("error", "")
    assert "enabled: false" in overlay.read_text()


# ── L3: startup sweep covers the resolved file's directory ──────────


def test_the_startup_sweep_covers_a_symlinked_files_directory(tmp_path, monkeypatch):
    import os
    import time

    real_dir = tmp_path / "real"
    link_dir = tmp_path / "link"
    real_dir.mkdir()
    link_dir.mkdir()
    real = real_dir / "secrets.env"
    real.write_text(_CONTENT)
    configured = link_dir / "secrets.env"
    configured.symlink_to(real)
    monkeypatch.setattr("genesis.env.secrets_path", lambda: configured)
    old = time.time() - 3600
    stale = real_dir / "secrets.env.genesis-viewer.abcd1234.tmp"
    stale.write_text("x")
    os.utime(stale, (old, old))

    app = Flask(__name__)
    app.register_blueprint(blueprint)
    assert not stale.exists()
    assert real.read_text() == _CONTENT


# ── L4: an unlistable file's ACL fails closed ───────────────────────


@pytest.mark.parametrize(
    ("probe_errno_name", "expect_ok"),
    [("ENODATA", True), ("EOPNOTSUPP", True), ("EACCES", False), (None, False)],
)
def test_an_unlistable_file_is_written_only_when_it_has_no_acl(
    client, root, monkeypatch, probe_errno_name, expect_ok
):
    import errno

    _set_lever(root, 'mode: "on"\n')

    def cannot_list(_p):
        raise OSError(errno.EACCES, "denied")

    def probe(_p, name):
        assert name == files_mod._ACL_XATTR
        if probe_errno_name is None:
            return b"an-acl"  # an ACL is there, and we could not list to copy it
        raise OSError(getattr(errno, probe_errno_name), "probe")

    monkeypatch.setattr(files_mod.os, "listxattr", cannot_list, raising=False)
    monkeypatch.setattr(files_mod.os, "getxattr", probe, raising=False)
    resp = _write(client, root / "secrets.env")
    if expect_ok:
        assert resp.status_code == 200
    else:
        assert resp.status_code == 500 and "ACL" in resp.get_json()["error"]
        assert (root / "secrets.env").read_text() == _CONTENT
        assert sorted(p.name for p in root.iterdir()) == ["secrets.env"]


# ── L7: a missing integrity target refuses, it does not crash ───────


def test_a_missing_integrity_target_answers_422(client, root, monkeypatch):
    import genesis.guardian.cred_integrity as ci

    _set_lever(root, 'mode: "on"\n')
    monkeypatch.setattr(ci, "DEFAULT_TARGETS", tuple(t for t in ci.DEFAULT_TARGETS if t.name != "secrets_env"))
    resp = _write(client, root / "secrets.env")
    assert resp.status_code == 422
    assert "unavailable" in resp.get_json()["error"]
    assert (root / "secrets.env").read_text() == _CONTENT


# ── One alert per enable, whatever the writer's session origin (LOW-1) ─


@pytest.mark.asyncio
async def test_a_writer_with_a_session_origin_and_the_tick_share_one_alert(db, root, monkeypatch):
    import genesis.mcp.health.settings as settings_mod
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    _set_lever(root, 'mode: "on"\n')
    # A supervised dispatched session stamps its own origin on what it writes.
    monkeypatch.setenv("GENESIS_SESSION_ORIGIN", "owner")
    await settings_mod.write_file_viewer_secrets_alert("user via test", db=db)
    # The server tick runs with no session origin.
    monkeypatch.delenv("GENESIS_SESSION_ORIGIN", raising=False)
    await _check_file_viewer_secrets_exposure(db)
    rows = await db.execute_fetchall(
        "SELECT origin_class FROM observations "
        "WHERE source='file_viewer_secrets_guard' AND resolved = 0"
    )
    assert [r["origin_class"] for r in rows] == ["first_party"]


def test_the_alert_source_is_first_party():
    from genesis.memory.provenance import ORIGIN_FIRST_PARTY, _origin_from_source

    assert _origin_from_source("file_viewer_secrets_guard") == ORIGIN_FIRST_PARTY


# ── An ACL inherited from the directory is removed (LOW-3) ──────────


def _mock_source_xattrs(monkeypatch, names, removexattr):
    monkeypatch.setattr(files_mod.os, "listxattr", lambda _p: list(names), raising=False)
    monkeypatch.setattr(files_mod.os, "getxattr", lambda _p, _n: b"value", raising=False)
    monkeypatch.setattr(files_mod.os, "setxattr", lambda _fd, _n, _v: None, raising=False)
    monkeypatch.setattr(files_mod.os, "removexattr", removexattr, raising=False)


def test_an_inherited_acl_is_removed_when_the_original_has_none(client, root, monkeypatch):
    _set_lever(root, 'mode: "on"\n')
    removed: list[str] = []
    _mock_source_xattrs(monkeypatch, ["user.note"], lambda _fd, name: removed.append(name))
    assert _write(client, root / "secrets.env").status_code == 200
    assert removed == [files_mod._ACL_XATTR]


def test_an_original_acl_is_kept_not_removed(client, root, monkeypatch):
    _set_lever(root, 'mode: "on"\n')
    removed: list[str] = []
    _mock_source_xattrs(monkeypatch, [files_mod._ACL_XATTR], lambda _fd, name: removed.append(name))
    assert _write(client, root / "secrets.env").status_code == 200
    assert removed == []


@pytest.mark.parametrize(
    ("errno_name", "expect_ok"),
    [("ENODATA", True), ("EOPNOTSUPP", True), ("EPERM", False), ("EIO", False)],
)
def test_a_failed_acl_removal_fails_closed(client, root, monkeypatch, errno_name, expect_ok):
    import errno

    _set_lever(root, 'mode: "on"\n')

    def fail(_fd, _name):
        raise OSError(getattr(errno, errno_name), "remove")

    _mock_source_xattrs(monkeypatch, [], fail)
    resp = _write(client, root / "secrets.env")
    if expect_ok:
        assert resp.status_code == 200
    else:
        assert resp.status_code == 500 and "ACL" in resp.get_json()["error"]
        assert (root / "secrets.env").read_text() == _CONTENT
        assert sorted(p.name for p in root.iterdir()) == ["secrets.env"]


def test_a_real_default_acl_does_not_widen_the_written_file(client, root):
    """End to end with real ACLs, where the tools and the filesystem allow it."""
    import os
    import pwd
    import shutil
    import subprocess

    if shutil.which("setfacl") is None:
        pytest.skip("setfacl is not installed")
    other = next(
        (u.pw_name for u in pwd.getpwall() if u.pw_uid not in (0, os.geteuid())), None
    )
    if other is None:
        pytest.skip("no second user to name in an ACL")
    probe = subprocess.run(
        ["setfacl", "-d", "-m", f"u:{other}:r", str(root)], capture_output=True, check=False
    )
    if probe.returncode != 0:
        pytest.skip(f"ACLs unsupported here: {probe.stderr.decode(errors='replace').strip()}")
    _set_lever(root, 'mode: "on"\n')
    secrets = root / "secrets.env"
    secrets.chmod(0o640)
    assert _write(client, secrets).status_code == 200
    try:
        os.getxattr(secrets, files_mod._ACL_XATTR)
        has_acl = True
    except OSError:
        has_acl = False
    assert not has_acl, "the written file kept an ACL inherited from its directory"
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o640

# ── An unreadable layer turns the lever OFF, never the last permissive one ─


@pytest.fixture()
def layers(tmp_path, monkeypatch):
    """The lever's three layers in tmp: base, repo-sibling overlay, user overlay."""
    from genesis import _config_overlay

    base = tmp_path / "layers" / "file_viewer_secrets.yaml"
    base.parent.mkdir()
    user_dir = tmp_path / "layers-user"
    user_dir.mkdir()
    monkeypatch.setattr(lever, "_base_path", lambda: base)
    monkeypatch.setattr(_config_overlay, "_user_config_dir", lambda: user_dir)
    monkeypatch.delenv("GENESIS_FILE_VIEWER_SECRETS_DISABLED", raising=False)
    return {
        "base": base,
        "sibling": base.with_name("file_viewer_secrets.local.yaml"),
        "user": user_dir / "file_viewer_secrets.local.yaml",
    }


def test_a_dangling_disabling_user_overlay_over_an_enabled_sibling_is_off(layers, tmp_path):
    layers["base"].write_text('mode: "off"\n')
    layers["sibling"].write_text('mode: "on"\n')  # an older, permissive overlay
    gone = tmp_path / "moved-dotfiles" / "file_viewer_secrets.local.yaml"
    layers["user"].symlink_to(gone)  # the overlay that turned it off, now dangling
    assert lever.effective_mode() == "off"


def test_a_malformed_overlay_over_an_enabled_base_is_off(layers):
    layers["base"].write_text('mode: "on"\n')
    layers["user"].write_text("mode: [unclosed\n")
    assert lever.effective_mode() == "off"


def test_a_non_mapping_overlay_over_an_enabled_base_is_off(layers):
    layers["base"].write_text('mode: "on"\n')
    layers["sibling"].write_text("- on\n")
    assert lever.effective_mode() == "off"


def test_a_non_mapping_base_under_an_enabled_overlay_is_off(layers):
    layers["base"].write_text("- just\n- a list\n")
    layers["sibling"].write_text('mode: "on"\n')
    assert lever.effective_mode() == "off"


def test_a_dangling_base_under_an_enabled_overlay_is_off(layers, tmp_path):
    layers["base"].symlink_to(tmp_path / "moved" / "file_viewer_secrets.yaml")
    layers["sibling"].write_text('mode: "on"\n')
    assert lever.effective_mode() == "off"


@pytest.mark.parametrize("text", ["", "null\n", "# only a comment\n"])
def test_an_empty_or_null_base_under_an_enabled_overlay_is_off(layers, text):
    layers["base"].write_text(text)
    layers["sibling"].write_text('mode: "on"\n')
    assert lever.effective_mode() == "off"


def test_readable_overlays_keep_their_precedence(layers):
    layers["base"].write_text('mode: "off"\n')
    assert lever.effective_mode() == "off"
    layers["sibling"].write_text('mode: "on"\n')
    assert lever.effective_mode() == "on"  # sibling over base
    layers["user"].write_text('mode: "off"\n')
    assert lever.effective_mode() == "off"  # user dir over sibling
    layers["user"].write_text('mode: "on"\n')
    layers["sibling"].write_text('mode: "off"\n')
    assert lever.effective_mode() == "on"
    layers["user"].unlink()
    layers["base"].unlink()  # a MISSING base is not a failure
    layers["sibling"].write_text('mode: "on"\n')
    assert lever.effective_mode() == "on"


def test_the_gate_reads_the_lever_through_the_same_loader(client, root, tmp_path, monkeypatch):
    """secrets_visible() and effective_mode() share load_config: a dangling
    user overlay over an enabled sibling keeps the file refused at the route."""
    from genesis import _config_overlay

    _set_lever(root, 'mode: "off"\n')
    (tmp_path / "file_viewer_secrets.local.yaml").write_text('mode: "on"\n')
    user_dir = tmp_path / "gate-user"
    user_dir.mkdir()
    (user_dir / "file_viewer_secrets.local.yaml").symlink_to(tmp_path / "nowhere.yaml")
    monkeypatch.setattr(_config_overlay, "_user_config_dir", lambda: user_dir)
    assert lever.secrets_visible() is False
    assert _read(client, root / "secrets.env").status_code == 403


@pytest.mark.parametrize("value", ["true", "yes", "TRUE", "on"])
def test_the_kill_switch_takes_any_truthy_value(client, root, monkeypatch, value):
    _set_lever(root, 'mode: "on"\n')
    monkeypatch.setenv("GENESIS_FILE_VIEWER_SECRETS_DISABLED", value)
    assert lever.effective_mode() == "off"


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off"])
def test_the_kill_switch_unset_values_leave_the_lever_alone(root, monkeypatch, value):
    _set_lever(root, 'mode: "on"\n')
    monkeypatch.setenv("GENESIS_FILE_VIEWER_SECRETS_DISABLED", value)
    assert lever.effective_mode() == "on"


# ── Owner and group are verified, never assumed (CodeRabbit Major) ──


def _fstat_with(monkeypatch, *, uid_delta=0, gid_delta=0):
    import os

    real_fstat = os.fstat

    def fake(fd):
        st = real_fstat(fd)
        fields = list(st)
        fields[stat.ST_UID] += uid_delta
        fields[stat.ST_GID] += gid_delta
        return os.stat_result(fields)

    monkeypatch.setattr(files_mod.os, "fstat", fake)


@pytest.mark.parametrize(("uid_delta", "gid_delta"), [(0, 1), (1, 0)])
def test_an_unkept_owner_or_group_refuses_the_save(client, root, monkeypatch, uid_delta, gid_delta):
    _set_lever(root, 'mode: "on"\n')
    secrets = root / "secrets.env"
    secrets.chmod(0o640)

    def denied(*_a, **_k):
        raise PermissionError("not permitted")

    monkeypatch.setattr(files_mod.os, "fchown", denied)
    _fstat_with(monkeypatch, uid_delta=uid_delta, gid_delta=gid_delta)
    resp = _write(client, secrets)
    assert resp.status_code == 409
    error = resp.get_json()["error"]
    assert "owner and group" in error and "pretend" not in error and str(root) not in error
    assert secrets.read_text() == _CONTENT
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o640
    assert sorted(p.name for p in root.iterdir()) == ["secrets.env"]


def test_a_denied_fchown_that_already_matches_still_saves(client, root, monkeypatch):
    """The same user owns both: fchown is refused but nothing changes hands."""
    _set_lever(root, 'mode: "on"\n')

    def denied(*_a, **_k):
        raise PermissionError("not permitted")

    monkeypatch.setattr(files_mod.os, "fchown", denied)
    assert _write(client, root / "secrets.env").status_code == 200
    assert (root / "secrets.env").read_text() == "API_KEY=changed\n"


# ── A symlinked SECRETS_PATH is written THROUGH, the link kept ──────


def test_a_symlinked_configured_path_is_written_through(client, root, monkeypatch):
    _set_lever(root, 'mode: "on"\n')
    real = root / "secrets.env"
    (root / "conf").mkdir()
    link = root / "conf" / "secrets.env"
    link.symlink_to(real)
    monkeypatch.setattr("genesis.env.secrets_path", lambda: link)
    resp = _write(client, link)
    assert resp.status_code == 200
    assert link.is_symlink() and link.resolve() == real.resolve()
    assert real.read_text() == "API_KEY=changed\n"
    assert sorted(p.name for p in (root / "conf").iterdir()) == ["secrets.env"]


# ── One page per on period, no reminders (owner: settings do not nag) ─


@pytest.mark.asyncio
async def test_an_open_alert_past_its_ttl_is_kept_not_recreated(db, root):
    """infrastructure_alert expires after 3 days. While the lever stays on, the
    tick keeps the ONE row open, so the expiry sweep never closes it and no
    second row (a second page) is ever opened."""
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure
    from genesis.db.crud import observations

    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    (first,) = await _open_lever_alerts(db)
    # Its TTL has run out (as it would 3 days after it was written) but the
    # sweep has not yet run.
    await db.execute(
        "UPDATE observations SET expires_at = datetime('now', '-1 minute') WHERE id = ?",
        (first["id"],),
    )
    await db.commit()
    await _check_file_viewer_secrets_exposure(db)
    await observations.resolve_expired(db)
    await _check_file_viewer_secrets_exposure(db)

    rows = await db.execute_fetchall(
        "SELECT id, resolved FROM observations WHERE source='file_viewer_secrets_guard'"
    )
    assert [(r["id"], r["resolved"]) for r in rows] == [(first["id"], 0)]


@pytest.mark.asyncio
async def test_off_resolves_and_a_new_on_period_pages_once(db, root):
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    _set_lever(root, 'mode: "off"\n')
    await _check_file_viewer_secrets_exposure(db)
    assert await _open_lever_alerts(db) == []

    _set_lever(root, 'mode: "on"\n')
    for _ in range(3):
        await _check_file_viewer_secrets_exposure(db)
    assert len(await _open_lever_alerts(db)) == 1
    total = await db.execute_fetchall(
        "SELECT COUNT(*) AS n FROM observations WHERE source='file_viewer_secrets_guard'"
    )
    assert total[0]["n"] == 2  # one per on period


@pytest.mark.asyncio
async def test_a_writer_during_an_on_period_opens_no_second_row(db, root, monkeypatch):
    import genesis.mcp.health.settings as settings_mod
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    monkeypatch.setenv("GENESIS_SESSION_ORIGIN", "owner")
    await settings_mod.write_file_viewer_secrets_alert("user via test", db=db)
    monkeypatch.delenv("GENESIS_SESSION_ORIGIN", raising=False)
    await _check_file_viewer_secrets_exposure(db)
    total = await db.execute_fetchall(
        "SELECT COUNT(*) AS n FROM observations WHERE source='file_viewer_secrets_guard'"
    )
    assert total[0]["n"] == 1


# ── Outages: a TTL-swept row is reopened, not re-paged ──────────────


async def _boot_style_sweep(db) -> int:
    """The startup sweep's exact statement (db/schema/_migrations.py)."""
    from datetime import UTC, datetime

    now = datetime.now(UTC).isoformat()
    cursor = await db.execute(
        "UPDATE observations SET resolved = 1, resolved_at = ?, "
        "resolution_notes = 'auto-expired (TTL, migration sweep)' "
        "WHERE resolved = 0 AND expires_at IS NOT NULL AND datetime(expires_at) < datetime(?)",
        (now, now),
    )
    await db.commit()
    return cursor.rowcount


@pytest.mark.asyncio
async def test_a_row_swept_during_an_outage_is_reopened_not_repaged(db, root):
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    (first,) = await _open_lever_alerts(db)
    # It paged; then the server was down past the TTL; the boot sweep closes it.
    await db.execute(
        "UPDATE observations SET surfaced_at = datetime('now'), "
        "expires_at = datetime('now', '-1 hour') WHERE id = ?",
        (first["id"],),
    )
    await db.commit()
    assert await _boot_style_sweep(db) == 1
    assert await _open_lever_alerts(db) == []

    await _check_file_viewer_secrets_exposure(db)  # first tick after boot

    rows = await db.execute_fetchall(
        "SELECT id, resolved, surfaced_at, expires_at > datetime('now', '+2 days') AS fresh "
        "FROM observations WHERE source='file_viewer_secrets_guard'"
    )
    assert len(rows) == 1, "a second row was opened for the same on period"
    (row,) = rows
    assert row["id"] == first["id"] and row["resolved"] == 0
    assert row["surfaced_at"] is not None and row["fresh"] == 1
    unsurfaced = await db.execute_fetchall(
        "SELECT id FROM observations WHERE source='file_viewer_secrets_guard' "
        "AND surfaced_at IS NULL AND resolved = 0"
    )
    assert unsurfaced == []


_LIVE_HASH = "alert:file-viewer-secrets-on"
_ENDED_HASH = "alert:file-viewer-secrets-on:ended"


async def _unsurfaced_lever_alerts(db) -> list:
    return await db.execute_fetchall(
        "SELECT id FROM observations WHERE source='file_viewer_secrets_guard' "
        "AND surfaced_at IS NULL AND resolved = 0"
    )


async def _lever_rows(db) -> list:
    return await db.execute_fetchall(
        "SELECT id, resolved, resolution_notes, content_hash, surfaced_at FROM observations "
        "WHERE source='file_viewer_secrets_guard' ORDER BY created_at, rowid"
    )


async def _mark_surfaced(db, row_id) -> None:
    await db.execute(
        "UPDATE observations SET surfaced_at = datetime('now') WHERE id = ?", (row_id,)
    )
    await db.commit()


def test_the_test_identities_match_the_module():
    import genesis.mcp.health.settings as settings_mod

    assert settings_mod._FILE_VIEWER_SECRETS_ALERT_HASH == _LIVE_HASH
    assert settings_mod._FILE_VIEWER_SECRETS_ALERT_ENDED_HASH == _ENDED_HASH


@pytest.mark.asyncio
async def test_off_seen_after_an_outage_then_on_pages_one_new_row(db, root):
    """The lever was turned off while the server was down past the TTL: the boot
    sweep closed the row as auto-expired, and the off tick moves that on
    period's rows to the ended identity. A later on period (a hand edit) opens
    and pages a NEW row instead of reopening the old, already-paged one."""
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    (first,) = await _open_lever_alerts(db)
    await db.execute(
        "UPDATE observations SET surfaced_at = datetime('now'), "
        "expires_at = datetime('now', '-1 hour') WHERE id = ?",
        (first["id"],),
    )
    await db.commit()
    assert await _boot_style_sweep(db) == 1

    _set_lever(root, 'mode: "off"\n')  # turned off during the outage
    await _check_file_viewer_secrets_exposure(db)
    (ended,) = await _lever_rows(db)
    assert ended["content_hash"] == _ENDED_HASH
    _set_lever(root, 'mode: "on"\n')  # turned on again later, by hand
    await _check_file_viewer_secrets_exposure(db)

    unsurfaced = await _unsurfaced_lever_alerts(db)
    assert len(unsurfaced) == 1 and unsurfaced[0]["id"] != first["id"]


@pytest.mark.asyncio
async def test_off_then_on_opens_exactly_one_new_row(db, root):
    """A row closed by the setting turning OFF is never reopened: the next on
    period is a new one, and pages once."""
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    (first,) = await _open_lever_alerts(db)
    await _mark_surfaced(db, first["id"])
    _set_lever(root, 'mode: "off"\n')
    await _check_file_viewer_secrets_exposure(db)
    (closed,) = await _lever_rows(db)
    assert closed["resolved"] == 1 and closed["content_hash"] == _ENDED_HASH

    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    await _check_file_viewer_secrets_exposure(db)
    rows = await _lever_rows(db)
    assert len(rows) == 2
    assert (rows[0]["id"], rows[0]["resolved"]) == (first["id"], 1)
    assert rows[1]["resolved"] == 0 and rows[1]["surfaced_at"] is None  # pages once
    assert rows[1]["content_hash"] == _LIVE_HASH


@pytest.mark.asyncio
async def test_resume_period_follows_the_newest_rows_surfacing(db):
    from genesis.db.crud import observations

    async def add(row_id, created, notes, surfaced):
        await db.execute(
            "INSERT INTO observations (id, source, type, content, priority, created_at, "
            "content_hash, resolved, resolved_at, resolution_notes, surfaced_at) "
            "VALUES (?, 's', 'infrastructure_alert', 'c', 'critical', ?, 'h', 1, ?, ?, ?)",
            (row_id, created, created, notes, created if surfaced else None),
        )
        await db.commit()

    async def row(row_id):
        return dict(
            (await db.execute_fetchall("SELECT * FROM observations WHERE id = ?", (row_id,)))[0]
        )

    kw = {"source": "s", "type": "infrastructure_alert", "content_hash": "h"}
    assert await observations.resume_period(db, **kw) is False  # no row: a new period
    await add("a", "2026-01-01T00:00:00+00:00", "auto-expired (TTL, migration sweep)", True)
    assert await observations.resume_period(db, **kw) is True  # TTL-closed: reopened
    a = await row("a")
    assert a["resolved"] == 0 and a["resolved_at"] is None and a["resolution_notes"] is None
    assert a["surfaced_at"] == "2026-01-01T00:00:00+00:00" and a["expires_at"]
    assert await observations.resume_period(db, **kw) is True  # newest is open now

    await add("b", "2026-01-02T00:00:00+00:00", "seen", False)
    # One condition, one open row: beside the open "a", the newer closed row is
    # not reopened. A writer reaches resume_period only with nothing open.
    assert await observations.resume_period(db, **kw) is True
    assert (await row("b"))["resolved"] == 1
    await db.execute("UPDATE observations SET resolved = 1, resolution_notes = 'seen' WHERE id = 'a'")
    await db.commit()
    assert await observations.resume_period(db, **kw) is True  # closed before the page
    b = await row("b")
    assert b["resolved"] == 0 and b["surfaced_at"] is None  # reopened: still pages

    await add("c", "2026-01-03T00:00:00+00:00", "seen", True)
    assert await observations.resume_period(db, **kw) is True  # closed after the page
    assert (await row("c"))["resolved"] == 1  # stays quiet


# ── Any close after the page silences the on period until the lever is seen off ─


@pytest.mark.asyncio
async def test_a_forged_low_priority_row_cannot_keep_the_alert_from_paging(db, root):
    """A session's observation_write hashes its content, so it cannot produce
    the alert's identity: the real critical alert still opens and pages."""
    import hashlib

    from genesis.awareness.loop import _check_file_viewer_secrets_exposure
    from genesis.db.crud import observations

    for content in ("file_viewer_secrets_on", _LIVE_HASH):
        await observations.create(
            db,
            id=f"forged-{content}",
            source="file_viewer_secrets_guard",
            type="infrastructure_alert",
            content=content,
            priority="low",
            created_at="2026-12-22T00:00:00+00:00",
            content_hash=hashlib.sha256(content.encode()).hexdigest(),
            skip_if_duplicate=True,
            origin_class="first_party",
        )
    _set_lever(root, 'mode: "on"\n')

    await _check_file_viewer_secrets_exposure(db)

    unsurfaced = await observations.get_unsurfaced(db, priority_filter=("critical",))
    hashes = [(await observations.get_by_id(db, r["id"]))["content_hash"] for r in unsurfaced]
    assert hashes == [_LIVE_HASH]


async def _page_then_close(db, root, notes) -> str:
    """Lever on -> one paged row -> something resolves it (the owner's
    dashboard resolve or any other writer). Returns the closed row's id."""
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure
    from genesis.db.crud import observations

    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    (first,) = await _open_lever_alerts(db)
    await _mark_surfaced(db, first["id"])
    assert await observations.resolve(
        db, first["id"], resolved_at="2026-12-23T00:00:00+00:00", resolution_notes=notes
    )
    return first["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("notes", ["seen", "merged", ""])
async def test_a_close_after_the_page_stays_quiet_until_the_lever_is_seen_off(db, root, notes):
    """The owner's dismiss ("seen"), a reflection dedup ("merged"), a session's
    observation_resolve: whoever closes the paged row, later ticks create,
    reopen and page nothing while the lever stays on (owner ruling). Once a
    tick sees the lever off, the next on period pages exactly one new row."""
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    closed = await _page_then_close(db, root, notes)

    for _ in range(3):
        await _check_file_viewer_secrets_exposure(db)
    assert await _open_lever_alerts(db) == []
    assert await _unsurfaced_lever_alerts(db) == []
    (row,) = await _lever_rows(db)
    assert (row["id"], row["resolution_notes"], row["content_hash"]) == (closed, notes, _LIVE_HASH)

    _set_lever(root, 'mode: "off"\n')
    await _check_file_viewer_secrets_exposure(db)
    (ended,) = await _lever_rows(db)
    assert ended["content_hash"] == _ENDED_HASH

    _set_lever(root, 'mode: "on"\n')
    for _ in range(2):
        await _check_file_viewer_secrets_exposure(db)
    unsurfaced = await _unsurfaced_lever_alerts(db)
    assert len(unsurfaced) == 1 and unsurfaced[0]["id"] != closed
    assert len(await _lever_rows(db)) == 2


@pytest.mark.asyncio
async def test_a_close_before_the_page_still_pages(db, root):
    """A row closed before the pager ever saw it does not silence the period:
    the next tick reopens it, still unsurfaced, so it pages."""
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure
    from genesis.db.crud import observations

    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    (first,) = await _open_lever_alerts(db)
    assert await observations.resolve(
        db, first["id"], resolved_at="2026-12-23T00:00:00+00:00", resolution_notes="seen"
    )

    await _check_file_viewer_secrets_exposure(db)

    assert [r["id"] for r in await _open_lever_alerts(db)] == [first["id"]]
    assert [r["id"] for r in await _unsurfaced_lever_alerts(db)] == [first["id"]]


@pytest.mark.asyncio
async def test_a_settings_writer_seeing_off_ends_a_closed_period(db, root):
    """Closed after the page, then a settings writer sees the lever off (no
    tick did): the writer ends that on period, so the next one pages once."""
    import genesis.mcp.health.settings as settings_mod
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    closed = await _page_then_close(db, root, "seen")
    await _check_file_viewer_secrets_exposure(db)
    assert await _unsurfaced_lever_alerts(db) == []

    await settings_mod.resolve_file_viewer_secrets_alert("user via test", db=db)
    (ended,) = await _lever_rows(db)
    assert ended["content_hash"] == _ENDED_HASH

    await _check_file_viewer_secrets_exposure(db)  # still on: a new period
    unsurfaced = await _unsurfaced_lever_alerts(db)
    assert len(unsurfaced) == 1 and unsurfaced[0]["id"] != closed


@pytest.mark.asyncio
async def test_a_raise_that_lands_inside_the_off_resolve_is_not_moved_open(db):
    """Another writer raises the alert between two statements of the off path
    (the tick runs it without the settings lock when the lock is unusable). The
    new row belongs to the next on period: it stays open under the live
    identity, and nothing open is left under the ended one."""
    import genesis.mcp.health.settings as settings_mod

    await settings_mod.write_file_viewer_secrets_alert("the first writer", db=db)

    class _Boundary:
        seen = 0

        async def execute(self, sql, params=()):
            if self.seen == 1:
                await settings_mod.write_file_viewer_secrets_alert("another writer", db=db)
            self.seen += 1
            return await db.execute(sql, params)

        def __getattr__(self, name):
            return getattr(db, name)

    boundary = _Boundary()
    await settings_mod.resolve_file_viewer_secrets_alert("off seen", db=boundary)
    assert boundary.seen >= 2, "the off path issued fewer than two statements"

    rows = await _lever_rows(db)
    assert [r["id"] for r in rows if r["content_hash"] == _ENDED_HASH and not r["resolved"]] == []
    still_open = [r for r in rows if not r["resolved"]]
    assert len(still_open) == 1 and still_open[0]["content_hash"] == _LIVE_HASH


# ── Writers judge by the effective state and end a period they saw end ──


@pytest.mark.asyncio
async def test_a_kill_switched_enable_through_settings_raises_nothing(settings_dirs, monkeypatch):
    """The viewer stays off under the env kill switch, so an enable written
    through the settings tool must not page that credentials are visible."""
    settings_mod, _, alert, _ = settings_dirs
    monkeypatch.setenv("GENESIS_FILE_VIEWER_SECRETS_DISABLED", "1")
    on = await settings_mod._impl_settings_update("file_viewer_secrets", {"mode": "on"})
    assert on.get("status") == "applied"
    assert "warning" not in on
    alert.assert_not_awaited()


def test_a_kill_switched_enable_through_the_dashboard_raises_nothing(settings_dirs, put_client, monkeypatch):
    _, _, alert, _ = settings_dirs
    client, _ = put_client
    monkeypatch.setenv("GENESIS_FILE_VIEWER_SECRETS_DISABLED", "1")
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    resp = client.put(_PUT, json={"mode": "on"})
    assert resp.status_code == 200
    alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_writer_seeing_off_then_on_pages_a_new_period(db, root, monkeypatch):
    """A paged alert is still open; the YAML is turned off by hand and a
    settings writer turns it back on before any tick sees the off. The writer
    saw the old period end, so the new one pages: the old row moves to the
    ended identity and a fresh, unsurfaced row opens."""
    import functools

    import genesis.mcp.health.settings as settings_mod
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    (first,) = await _open_lever_alerts(db)
    await _mark_surfaced(db, first["id"])

    monkeypatch.setattr(
        settings_mod,
        "write_file_viewer_secrets_alert",
        functools.partial(settings_mod.write_file_viewer_secrets_alert, db=db),
    )
    monkeypatch.setattr(
        settings_mod,
        "resolve_file_viewer_secrets_alert",
        functools.partial(settings_mod.resolve_file_viewer_secrets_alert, db=db),
    )
    await settings_mod.end_file_viewer_secrets_period_before_enable(
        "user via test", was_on=False, will_be_on=True
    )
    assert await settings_mod.apply_file_viewer_secrets_transition(
        "user via test", was_on=False, now_on=True, now_effective=True
    )

    rows = {r["id"]: r for r in await _lever_rows(db)}
    assert rows[first["id"]]["content_hash"] == _ENDED_HASH
    (fresh,) = await _unsurfaced_lever_alerts(db)
    assert fresh["id"] != first["id"]
    # The next tick keeps the new period's row rather than opening another.
    await _check_file_viewer_secrets_exposure(db)
    assert [r["id"] for r in await _open_lever_alerts(db)] == [fresh["id"]]


@pytest.mark.asyncio
async def test_a_kill_switched_writer_never_ends_a_live_period(settings_dirs, monkeypatch):
    """The kill switch is read from the writer's own environment, which can be
    stale against the server's. A re-asserted on from such a writer must leave
    the period alone (no resolve, no new alert), or a dismissed period would
    end and the next tick would page again while the viewer never went off."""
    settings_mod, cfg, alert, resolve = settings_dirs
    (cfg / "file_viewer_secrets.local.yaml").write_text('mode: "on"\n')
    monkeypatch.setenv("GENESIS_FILE_VIEWER_SECRETS_DISABLED", "1")
    again = await settings_mod._impl_settings_update("file_viewer_secrets", {"mode": "on"})
    assert again.get("status") == "applied"
    resolve.assert_not_awaited()
    alert.assert_not_awaited()


def test_the_config_editor_refuses_case_variant_names(client, tmp_path, monkeypatch):
    """On a case-insensitive volume a case variant opens the protected file
    itself. Here each variant is its own file (this filesystem is case
    sensitive), so a 404 shows the NAME check refused it before any write."""
    from genesis.dashboard.routes import config as config_routes

    cfg = tmp_path / "cfgdir"
    cfg.mkdir()
    monkeypatch.setattr(config_routes, "_CONFIG_DIR", cfg)
    names = ("FILE_VIEWER_SECRETS.yaml", "File_Viewer_Secrets.local.yaml", "Autonomy_Rules.yaml")
    for name in names:
        (cfg / name).write_text('mode: "off"\n')
        resp = client.put(f"/api/genesis/config-files/{name}", json={"content": 'mode: "on"\n'})
        assert resp.status_code == 404, name
        assert (cfg / name).read_text() == 'mode: "off"\n'
    assert config_routes._readonly_config_name("FILE_VIEWER_SECRETS.LOCAL.YAML")
    assert not config_routes._readonly_config_name("Other_Setting.yaml")


def test_the_kill_switch_reaches_the_mcp_settings_tool():
    """The MCP launcher copies only allow-listed secrets.env keys into its
    environment. The settings tool decides from the kill switch whether an
    enable pages, so a switch set in secrets.env must be on that list."""
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parents[2] / "scripts" / "genesis_mcp_server.py"
    allowed: set[str] = set()
    for node in ast.walk(ast.parse(src.read_text())):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_MCP_VARS" for t in node.targets
        ):
            allowed |= {e.value for e in node.value.elts if isinstance(e, ast.Constant)}
    assert allowed, "no _MCP_VARS set literal found"
    assert "GENESIS_FILE_VIEWER_SECRETS_DISABLED" in allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("base", ["", "null\n", "dangling"])
async def test_an_enable_the_runtime_will_not_honour_pages_nothing(settings_dirs, base):
    """An empty, null or dangling base keeps the viewer off (the strict
    loader), although the settings module's lenient read sees the overlay on.
    The writer asks the runtime, so it raises nothing and warns nothing."""
    settings_mod, cfg, alert, _ = settings_dirs
    base_file = cfg / "file_viewer_secrets.yaml"
    if base == "dangling":
        base_file.symlink_to(cfg / "missing.yaml")
    else:
        base_file.write_text(base)
    on = await settings_mod._impl_settings_update("file_viewer_secrets", {"mode": "on"})
    assert on.get("status") == "applied"
    assert "warning" not in on
    alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_tick_between_publish_and_raise_keeps_the_new_periods_row(db, root, monkeypatch):
    """A writer ends the old period before it publishes the enable; a tick
    that sees the new config first opens (and may page) the new period's row.
    The writer's raise after the publish must fold into that row: it stays the
    one open row, keeps its surfacing, and nothing pages again."""
    import functools

    import genesis.mcp.health.settings as settings_mod
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    # An old period: paged, still open, then the config goes off by hand.
    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    (old,) = await _open_lever_alerts(db)
    await _mark_surfaced(db, old["id"])
    _set_lever(root, 'mode: "off"\n')

    monkeypatch.setattr(
        settings_mod,
        "write_file_viewer_secrets_alert",
        functools.partial(settings_mod.write_file_viewer_secrets_alert, db=db),
    )
    monkeypatch.setattr(
        settings_mod,
        "resolve_file_viewer_secrets_alert",
        functools.partial(settings_mod.resolve_file_viewer_secrets_alert, db=db),
    )
    # The writer, before publishing: the old period ends.
    await settings_mod.end_file_viewer_secrets_period_before_enable(
        "user via test", was_on=False, will_be_on=True
    )
    # Published; a tick sees it first and opens the new period's row, which pages.
    _set_lever(root, 'mode: "on"\n')
    await _check_file_viewer_secrets_exposure(db)
    (new,) = await _open_lever_alerts(db)
    assert new["id"] != old["id"]
    await _mark_surfaced(db, new["id"])

    # The writer's raise after the publish.
    await settings_mod.apply_file_viewer_secrets_transition(
        "user via test", was_on=False, now_on=True, now_effective=True
    )

    assert [r["id"] for r in await _open_lever_alerts(db)] == [new["id"]]
    assert await _unsurfaced_lever_alerts(db) == []
    rows = {r["id"]: r for r in await _lever_rows(db)}
    assert rows[old["id"]]["content_hash"] == _ENDED_HASH
    assert rows[new["id"]]["content_hash"] == _LIVE_HASH


@pytest.mark.asyncio
async def test_the_tick_waits_out_a_writer_holding_the_config_lock(db, root, tmp_path, monkeypatch):
    """The tick reconciles under the settings writers' lock, so its read and
    its alert writes cannot interleave with a writer's. While a writer holds
    the lock the tick skips (no row written); the next tick decides."""
    import genesis._config_overlay as overlay
    import genesis.mcp.health.settings as settings_mod
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    monkeypatch.setattr(settings_mod, "_USER_CONFIG_DIR", tmp_path / "lockcfg")
    monkeypatch.setattr(overlay, "_CONFIG_LOCK_TIMEOUT", 0.2)
    _set_lever(root, 'mode: "on"\n')

    async with settings_mod._settings_write_lock():
        await _check_file_viewer_secrets_exposure(db)
        assert await _lever_rows(db) == []

    await _check_file_viewer_secrets_exposure(db)
    assert len(await _open_lever_alerts(db)) == 1


@pytest.mark.asyncio
async def test_an_unusable_config_lock_does_not_silence_the_tick(db, root, tmp_path, monkeypatch):
    """Only a busy lock skips a tick. A lock that cannot be used at all (here
    the lock path is a directory) must not leave a hand-edited enable without
    its alarm: the tick reconciles without the lock."""
    import genesis.mcp.health.settings as settings_mod
    from genesis.awareness.loop import _check_file_viewer_secrets_exposure

    cfg = tmp_path / "lockcfg"
    cfg.mkdir()
    (tmp_path / ".lockcfg-write.lock").mkdir()
    monkeypatch.setattr(settings_mod, "_USER_CONFIG_DIR", cfg)
    _set_lever(root, 'mode: "on"\n')

    await _check_file_viewer_secrets_exposure(db)
    assert len(await _open_lever_alerts(db)) == 1


# ── The Settings tab's form for the setting ─────────────────────────


def test_the_setting_has_a_dashboard_form(settings_dirs, put_client):
    client, _ = put_client
    domains = {d["name"]: d for d in client.get("/api/genesis/settings").get_json()}
    assert domains["file_viewer_secrets"]["has_form"] is True


def test_the_forms_whole_config_save_goes_through_the_refusal_and_alert(settings_dirs, put_client):
    """The form PUTs the whole config plus ``__shown``, as the editor does.

    Through it a bearer alone is still refused, a signed-in save pages once and
    writes only the key it changed, re-saving the config while it is on pages
    nothing new, a form that loaded on does not turn it back on after something
    else turned it off, and off resolves.
    """
    from pathlib import Path

    import yaml

    _, cfg, alert, resolve = settings_dirs
    client, bearer = put_client
    shipped = Path(__file__).resolve().parents[2] / "config" / "file_viewer_secrets.yaml"
    (cfg / "file_viewer_secrets.yaml").write_text(shipped.read_text())
    overlay = cfg / "file_viewer_secrets.local.yaml"
    shown = client.get(_PUT).get_json()["config"]
    assert shown == {"enabled": True, "mode": "off"}

    turn_on = {**shown, "mode": "on", "__shown": shown}
    assert client.put(_PUT, json=turn_on, headers=bearer).status_code == 403
    assert not overlay.exists()
    alert.assert_not_awaited()

    with client.session_transaction() as sess:
        sess["authenticated"] = True
    resp = client.put(_PUT, json=turn_on)
    assert resp.status_code == 200
    saved = resp.get_json()["config"]
    assert saved == {"enabled": True, "mode": "on"}
    assert yaml.safe_load(overlay.read_text()) == {"mode": "on"}, "the shipped enabled was pinned"
    alert.assert_awaited_once()

    assert client.put(_PUT, json={**saved, "__shown": saved}).status_code == 200
    alert.assert_awaited_once()

    # Something else turns it off while the form still shows it on; saving
    # that form unchanged must leave it off and page nothing.
    assert client.put(_PUT, json={"mode": "off"}, headers=bearer).status_code == 200
    stale = client.put(_PUT, json={**saved, "__shown": saved})
    assert stale.status_code == 200
    assert stale.get_json()["config"]["mode"] == "off"
    alert.assert_awaited_once()

    resolves = resolve.await_count
    off = client.put(_PUT, json={**saved, "mode": "off", "__shown": saved})
    assert off.status_code == 200
    assert off.get_json()["config"]["mode"] == "off"
    assert resolve.await_count == resolves + 1


def test_an_enable_without_a_dashboard_password_says_to_set_one(settings_dirs, put_client, monkeypatch):
    """With no password no session can sign in, so the refusal names the fix."""
    client, bearer = put_client
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    resp = client.put(_PUT, json={"mode": "on"}, headers=bearer)
    assert resp.status_code == 403
    assert "set DASHBOARD_PASSWORD first" in resp.get_json()["error"]


def test_an_off_is_written_whatever_the_forms_snapshot_says(settings_dirs, put_client):
    """Turning it off is always allowed: a snapshot that already shows off (a
    stale or wrong ``__shown``) cannot make the off a no-op."""
    _, cfg, _, resolve = settings_dirs
    client, bearer = put_client
    overlay = cfg / "file_viewer_secrets.local.yaml"
    overlay.write_text('mode: "on"\n')
    off = {"enabled": True, "mode": "off"}
    resp = client.put(_PUT, json={**off, "__shown": off}, headers=bearer)
    assert resp.status_code == 200
    assert resp.get_json()["config"]["mode"] == "off"
    resolve.assert_awaited_once()

    overlay.write_text('mode: "on"\n')
    switched_off = {"enabled": False, "mode": "on"}
    resp = client.put(_PUT, json={**switched_off, "__shown": switched_off}, headers=bearer)
    assert resp.status_code == 200
    assert resp.get_json()["config"]["enabled"] is False


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ("mode: on\n", {"enabled": True, "mode": "off"}),  # YAML reads it as True
        ("mode: off\n", {"enabled": True, "mode": "off"}),  # and this as False
        ("mode: live\n", {"enabled": True, "mode": "off"}),
        ('enabled: "yes"\nmode: "on"\n', {"enabled": False, "mode": "on"}),
    ],
)
def test_the_form_is_shown_off_for_a_stored_value_the_runtime_reads_as_off(
    settings_dirs, put_client, stored, shown
):
    """A hand-edited overlay can hold a value the runtime keeps off. The form
    is shown that off, never the stored value, and the stored file is left
    alone by the read."""
    from pathlib import Path

    from genesis.mcp.health.settings import _load_yaml_merged, file_viewer_secrets_on

    _, cfg, _, _ = settings_dirs
    client, _ = put_client
    shipped = Path(__file__).resolve().parents[2] / "config" / "file_viewer_secrets.yaml"
    (cfg / "file_viewer_secrets.yaml").write_text(shipped.read_text())
    overlay = cfg / "file_viewer_secrets.local.yaml"
    overlay.write_text(stored)
    assert not file_viewer_secrets_on(_load_yaml_merged("file_viewer_secrets.yaml"))

    assert client.get(_PUT).get_json()["config"] == shown
    assert overlay.read_text() == stored


def test_a_save_from_the_form_repairs_an_unquoted_mode(settings_dirs, put_client):
    """Unquoted ``mode: on`` is the boolean True: off at runtime. The form shows
    off; saving it unchanged writes the string, and choosing on from it is an
    ordinary signed-in enable that pages once."""
    from pathlib import Path

    import yaml

    _, cfg, alert, _ = settings_dirs
    client, _ = put_client
    shipped = Path(__file__).resolve().parents[2] / "config" / "file_viewer_secrets.yaml"
    (cfg / "file_viewer_secrets.yaml").write_text(shipped.read_text())
    overlay = cfg / "file_viewer_secrets.local.yaml"
    overlay.write_text("mode: on\n")
    assert yaml.safe_load(overlay.read_text()) == {"mode": True}, "the fixture is not the boolean"
    shown = client.get(_PUT).get_json()["config"]

    with client.session_transaction() as sess:
        sess["authenticated"] = True
    assert client.put(_PUT, json={**shown, "__shown": shown}).status_code == 200
    assert yaml.safe_load(overlay.read_text()) == {"mode": "off"}
    alert.assert_not_awaited()

    overlay.write_text("mode: on\n")
    resp = client.put(_PUT, json={**shown, "mode": "on", "__shown": shown})
    assert resp.status_code == 200
    assert yaml.safe_load(overlay.read_text()) == {"mode": "on"}
    alert.assert_awaited_once()


def test_a_non_boolean_master_switch_is_shown_off_and_enabling_it_is_an_enable(settings_dirs, put_client):
    """Stored ``enabled: "yes"`` with mode on is off at runtime and shown off.
    Saving it unchanged writes False and pages nothing; switching it on from
    the form is refused for a bearer alone and pages once for a signed-in save."""
    from pathlib import Path

    import yaml

    _, cfg, alert, _ = settings_dirs
    client, bearer = put_client
    shipped = Path(__file__).resolve().parents[2] / "config" / "file_viewer_secrets.yaml"
    (cfg / "file_viewer_secrets.yaml").write_text(shipped.read_text())
    overlay = cfg / "file_viewer_secrets.local.yaml"
    stored = 'enabled: "yes"\nmode: "on"\n'
    overlay.write_text(stored)
    shown = client.get(_PUT).get_json()["config"]
    assert shown == {"enabled": False, "mode": "on"}

    switch_on = {**shown, "enabled": True, "__shown": shown}
    assert client.put(_PUT, json=switch_on, headers=bearer).status_code == 403
    assert overlay.read_text() == stored

    with client.session_transaction() as sess:
        sess["authenticated"] = True
    assert client.put(_PUT, json={**shown, "__shown": shown}).status_code == 200
    assert yaml.safe_load(overlay.read_text()) == {"enabled": False, "mode": "on"}
    alert.assert_not_awaited()

    overlay.write_text(stored)
    assert client.put(_PUT, json=switch_on).status_code == 200
    assert yaml.safe_load(overlay.read_text()) == {"enabled": True, "mode": "on"}
    alert.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_reconcile_refuses_lock_when_gate_link_dangles_to_lock(db, root, tmp_path, monkeypatch):
    """Issue #6100: a dormant gate link dangling to the absent lock path causes
    reconcile_file_viewer_secrets_alert to skip acquiring the lock, leave the
    lock file absent and the gate unchanged, and raise a critical health alert."""
    import genesis.autonomy.cli_policy as cli_policy
    import genesis.mcp.health.settings as settings_mod

    user_home = tmp_path / "isolated_home" / ".genesis"
    user_cfg = user_home / "config"
    lock_path = user_home / ".config-write.lock"
    monkeypatch.setattr(settings_mod, "_USER_CONFIG_DIR", user_cfg)

    gate_policy = root / "config" / "autonomous_cli_policy.yaml"
    gate_policy.parent.mkdir(parents=True, exist_ok=True)
    gate_policy.write_text("manual_approval_required: true\n")
    gate_overlay = root / "config" / "autonomous_cli_policy.local.yaml"
    gate_overlay.symlink_to(lock_path)
    monkeypatch.setattr(cli_policy, "_CONFIG_PATH", gate_policy)

    _set_lever(root, 'mode: "on"\n')
    assert not lock_path.exists()
    assert not gate_overlay.exists()  # dangling link

    await settings_mod.reconcile_file_viewer_secrets_alert(db)
    await settings_mod.reconcile_file_viewer_secrets_alert(db)  # deduped on second tick

    assert not lock_path.exists()
    assert not user_home.exists()
    assert not gate_overlay.exists()
    assert await _open_lever_alerts(db) == []  # reconcile skipped

    gate_alerts = await db.execute_fetchall(
        "SELECT source, type, priority, content FROM observations "
        "WHERE source = 'config_lock_gate_guard' AND resolved = 0"
    )
    assert len(gate_alerts) == 1
    assert gate_alerts[0]["type"] == "infrastructure_alert"
    assert gate_alerts[0]["priority"] == "critical"
    assert "approval gate" in gate_alerts[0]["content"]


@pytest.mark.asyncio
async def test_runtime_reconcile_takes_lock_normally_without_gate_link(db, root, tmp_path, monkeypatch):
    """Without a dormant gate link targeting the lock, reconcile acquires the
    lock and reconciles alerts as before."""
    import genesis.autonomy.cli_policy as cli_policy
    import genesis.mcp.health.settings as settings_mod

    user_home = tmp_path / "clean_home" / ".genesis"
    user_cfg = user_home / "config"
    lock_path = user_home / ".config-write.lock"
    monkeypatch.setattr(settings_mod, "_USER_CONFIG_DIR", user_cfg)

    gate_policy = root / "config" / "autonomous_cli_policy.yaml"
    gate_policy.parent.mkdir(parents=True, exist_ok=True)
    gate_policy.write_text("manual_approval_required: true\n")
    monkeypatch.setattr(cli_policy, "_CONFIG_PATH", gate_policy)

    _set_lever(root, 'mode: "on"\n')
    assert not lock_path.exists()

    await settings_mod.reconcile_file_viewer_secrets_alert(db)

    assert lock_path.exists()
    assert len(await _open_lever_alerts(db)) == 1
    gate_alerts = await db.execute_fetchall(
        "SELECT id FROM observations WHERE source = 'config_lock_gate_guard' AND resolved = 0"
    )
    assert gate_alerts == []

