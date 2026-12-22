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


def test_write_logs_its_outcome_with_the_remote_address(client, root, caplog):
    _set_lever(root, 'mode: "on"\n')
    with caplog.at_level(logging.WARNING, logger=files_mod.logger.name):
        assert _write(client, root / "secrets.env").status_code == 200
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("secrets file written" in m and "remote 127.0.0.1" in m for m in messages)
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
