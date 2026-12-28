"""The raw config editor cannot turn the approval gate off silently.

The settings page asks for confirmation before ``manual_approval_required``
goes off, and announces it. The raw editor (PUT /api/genesis/config-files/...)
writes ``autonomous_cli_policy.yaml`` or its local overlay as text, so it must
judge the gate the way the gate reads it: base plus the overlay it loads,
with any falsy value counting as off.
"""

from __future__ import annotations

from pathlib import Path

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
    monkeypatch.setattr("genesis.mcp.health.settings._USER_CONFIG_DIR", user_dir)
    monkeypatch.delenv("GENESIS_AUTONOMOUS_CLI_APPROVAL_ENABLED", raising=False)
    events = []

    async def _disabled():
        events.append("disabled")

    async def _resolved(actor):
        events.append(f"resolved:{actor}")

    async def _latent(in_force_on=None, where=None):
        events.append({True: "latent:on", False: "latent:off"}.get(in_force_on, "latent:?"))

    monkeypatch.setattr(config_mod, "_notify_gate_disabled", _disabled)
    monkeypatch.setattr(config_mod, "_notify_gate_disabled_latent", _latent)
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
    # The raw editor shows only ``error``: it alone must say where to go.
    assert "Settings page" in resp.get_json()["error"]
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


def test_a_base_disable_under_an_overlay_is_asked_for(editor):
    """Base off under a user overlay that keeps the gate on: the gate stays on
    for now, but the base is what the loader falls back to once the overlay
    goes. This test used to expect a silent 200; that let a latent disable
    through unannounced (remove the overlay and the gate is off), so the base
    is now judged against the fallback chain too: 409, then a latent notice."""
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, config_dir, user_dir, events = editor
    (user_dir / LOCAL).write_text("manual_approval_required: true\n")
    content = "manual_approval_required: false\n"
    resp = _put(client, BASE, content)
    assert resp.status_code == 409
    assert events == []
    resp = _put(client, BASE, content, confirm_disable_approval_gate=True)
    assert resp.status_code == 200
    assert events == ["latent:on"]
    assert load_autonomous_cli_policy(config_dir / BASE).manual_approval_required is True
    (user_dir / LOCAL).unlink()
    assert load_autonomous_cli_policy(config_dir / BASE).manual_approval_required is False


@pytest.mark.parametrize("user_overlay", [True, False])
def test_a_base_disable_behind_the_fallback_overlay_is_asked_for(editor, user_overlay):
    """Every link of the loader's fallback chain counts: with the repo sibling
    keeping the gate on (behind a user overlay or in force itself), a base
    disable is latent until that sibling goes."""
    client, config_dir, user_dir, events = editor
    if user_overlay:
        (user_dir / LOCAL).write_text("reask_interval_hours: 6\n")
    (config_dir / LOCAL).write_text("manual_approval_required: true\n")
    assert _put(client, BASE, "manual_approval_required: false\n").status_code == 409
    assert events == []


@pytest.mark.parametrize("fallback_state", ["absent", "directory", "inspection_error"])
def test_a_base_change_keeping_every_link_on_requires_regular_policy_inputs(
    editor, monkeypatch, fallback_state,
):
    client, config_dir, user_dir, events = editor
    (user_dir / LOCAL).write_text("manual_approval_required: true\n")
    fallback = config_dir / LOCAL
    if fallback_state == "directory":
        fallback.mkdir()
    elif fallback_state == "inspection_error":
        stat_path = type(fallback).stat

        def unavailable(path, *args, **kwargs):
            if path == fallback:
                raise PermissionError("synthetic metadata inspection error")
            return stat_path(path, *args, **kwargs)

        monkeypatch.setattr(type(fallback), "stat", unavailable)
    before = (config_dir / BASE).read_text()
    content = "manual_approval_required: true\nreask_interval_hours: 6\n"

    resp = _put(client, BASE, content)

    assert resp.status_code == (200 if fallback_state == "absent" else 403)
    assert (config_dir / BASE).read_text() == (content if fallback_state == "absent" else before)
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


@pytest.mark.parametrize("field", ["reask_interval_hours: .inf", "reask_overrides: {task: .inf}"])
@pytest.mark.parametrize("source", ["base", "overlay", "fallback", "masked_base"])
def test_invalid_full_policy_refused_before_publication(editor, field, source):
    client, config, user, events = editor
    name = BASE if source in ("base", "masked_base") else LOCAL
    if source in ("fallback", "masked_base"):
        (user / LOCAL).write_text("reask_interval_hours: 3\nreask_overrides: {task: 1}\n")
    target = config / name
    target.write_text("manual_approval_required: false\n")
    before = target.read_bytes()
    response = _put(client, name, f"manual_approval_required: true\n{field}\n")
    assert response.status_code == 422
    assert target.read_bytes() == before
    assert events == []


def test_unknown_prior_policy_refuses_repair(editor):
    client, config, _, events = editor
    target = config / BASE
    target.write_text("reask_interval_hours: .inf\n")
    before = target.read_bytes()
    assert _put(client, BASE, "manual_approval_required: true\n").status_code == 403
    assert target.read_bytes() == before
    assert events == []


@pytest.mark.parametrize("failure", ["open", "read", "close"])
def test_required_fallback_io_error_is_not_absence(editor, monkeypatch, failure):
    import errno
    import os
    from contextlib import contextmanager

    import genesis.dashboard.routes.config as routes

    client, config, user, events = editor
    (user / LOCAL).write_text("manual_approval_required: true\n")
    fallback = config / LOCAL
    fallback.write_text("reask_interval_hours: 3\n")
    before = (config / BASE).read_bytes()
    real_open, real_close = os.open, os.close
    descriptors = set()

    def fail():
        raise OSError(errno.EIO, "synthetic policy I/O failure")

    def opening(path, flags, *args, **kwargs):
        if path == fallback and failure == "open":
            fail()
        fd = real_open(path, flags, *args, **kwargs)
        if path == fallback:
            descriptors.add(fd)
        return fd

    def closing(fd):
        real_close(fd)
        if fd in descriptors:
            descriptors.remove(fd)
            if failure == "close":
                fail()

    @contextmanager
    def stream(fd, **kwargs):
        with open(fd, **kwargs) as handle:
            if fd in descriptors and failure == "read":
                handle.read = fail
            yield handle

    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(os, "close", closing)
    monkeypatch.setattr(routes, "open", stream, raising=False)
    assert _put(client, BASE, "reask_interval_hours: 8\n").status_code == 403
    assert (config / BASE).read_bytes() == before
    assert not descriptors
    assert events == []


def test_existing_policy_requires_actual_write_permission(editor):
    import os

    client, config, _, events = editor
    target = config / BASE
    target.chmod(0o444)
    if os.access(target, os.W_OK):
        pytest.skip("privileged process can write this file")
    before = target.read_bytes()
    assert _put(client, BASE, "reask_interval_hours: 3\n").status_code == 403
    assert target.read_bytes() == before
    assert events == []


def test_editor_shares_managed_lock_only_for_policy(editor, monkeypatch):
    import fcntl

    client, config, user, events = editor
    monkeypatch.setattr("genesis._config_overlay._CONFIG_LOCK_TIMEOUT", 0.05)
    before = (config / BASE).read_bytes()
    (config / "other.yaml").write_text("a: 1\n")
    with (user.parent / f".{user.name}-write.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert _put(client, "other.yaml", "a: 2\n").status_code == 200
        assert _put(client, BASE, "reask_interval_hours: 5\n").status_code == 503
        assert (config / BASE).read_bytes() == before
        assert events == []
    assert _put(client, BASE, "reask_interval_hours: 5\n").status_code == 200


@pytest.mark.parametrize("interrupt", [PermissionError, OSError, None])
def test_policy_publication_is_atomic_and_serialized(editor, monkeypatch, interrupt):
    import asyncio
    import os
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    from genesis.mcp.health import settings

    client, config, user, events = editor
    monkeypatch.setattr(settings, "_CONFIG_DIR", config)
    monkeypatch.setattr("genesis._config_overlay._CONFIG_LOCK_TIMEOUT", 0.05)
    target = config / BASE
    before = target.read_bytes()
    content = "manual_approval_required: false\nreask_interval_hours: 0\n"
    replace = os.replace
    observed = []

    def publish(tmp, dest):
        assert Path(dest) == target
        assert target.read_bytes() == before
        assert Path(tmp).read_text() == content
        assert events == []
        # A different worker must not publish a competing overlay between
        # the editor's decision and the atomic replace.
        with ThreadPoolExecutor(max_workers=1) as pool:
            update = settings._impl_settings_update("autonomous_cli_policy", {"reask_interval_hours": 6})
            result = pool.submit(asyncio.run, update).result(timeout=3)
        observed.append(result.get("error"))
        if interrupt:
            raise interrupt("synthetic interruption before replace")
        replace(tmp, dest)

    monkeypatch.setattr(os, "replace", publish)
    response = _put(client, BASE, content, confirm_disable_approval_gate=True)
    assert observed == ["Could not lock the local configuration directory"]
    assert not (user / LOCAL).exists()
    assert response.status_code == (500 if interrupt else 200)
    assert target.read_bytes() == (before if interrupt else content.encode())
    assert events == ([] if interrupt else ["disabled"])
    assert list(config.glob("*.tmp")) == []


def test_saved_policy_preserves_runtime_defaults_and_zero(editor, monkeypatch):
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, config, _, events = editor
    monkeypatch.setenv("GENESIS_AUTONOMOUS_CLI_REASK_INTERVAL_HOURS", "18")
    content = "reask_interval_hours: bad\nreask_overrides: {a: -1, b: 0, c: invalid}\n"
    assert _put(client, BASE, content).status_code == 200
    policy = load_autonomous_cli_policy(config / BASE)
    assert policy.manual_approval_required is True
    assert policy.reask_interval_hours == 18
    assert policy.reask_overrides == {"a": 0, "b": 0}
    assert policy.source == f"config:{BASE}"
    assert events == []


@pytest.mark.parametrize("was_on", [True, False])
@pytest.mark.parametrize("superseded", [True, False])
def test_delayed_editor_action_rechecks_effective_state(editor, monkeypatch, was_on, superseded):
    import asyncio

    client, config, user, events = editor
    pending = []
    monkeypatch.setattr("genesis.dashboard.routes.config._on_runtime", pending.append)
    (config / BASE).write_text(f"manual_approval_required: {was_on}\n")
    response = _put(client, BASE, f"manual_approval_required: {not was_on}\n",
                    confirm_disable_approval_gate=True)
    assert response.status_code == 200
    # Adding a reminder-only overlay changes the fallback chain but leaves
    # the effective approval state and the pending action intact.
    (user / LOCAL).write_text(
        f"manual_approval_required: {was_on}\n" if superseded else "reask_interval_hours: 6\n"
    )
    [action] = pending
    asyncio.run(action)
    expected = "disabled" if was_on else "resolved:user via dashboard config editor"
    assert events == ([] if superseded else [expected])


@pytest.mark.parametrize("still_disabled", [True, False])
def test_delayed_latent_notice_follows_the_saved_source(editor, monkeypatch, still_disabled):
    import asyncio

    client, config, user, events = editor
    pending = []
    monkeypatch.setattr("genesis.dashboard.routes.config._on_runtime", pending.append)
    (user / LOCAL).write_text("manual_approval_required: false\n")
    (config / LOCAL).write_text("manual_approval_required: true\n")
    response = _put(client, LOCAL, "manual_approval_required: false\n",
                    confirm_disable_approval_gate=True)
    assert response.status_code == 200
    (user / LOCAL).write_text("manual_approval_required: true\n")
    if not still_disabled:
        (config / LOCAL).write_text("manual_approval_required: true\n")
    [action] = pending
    asyncio.run(action)
    assert events == (["latent:on"] if still_disabled else [])


def test_uninspectable_policy_target_refused(editor, monkeypatch):
    from pathlib import Path

    client, config, _, events = editor
    target = config / BASE
    before = target.read_bytes()
    original = Path.stat

    def unavailable(path, *args, **kwargs):
        if path == target:
            raise PermissionError("synthetic target inspection error")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", unavailable)
    assert _put(client, BASE, "reask_interval_hours: 6\n").status_code == 403
    assert target.read_bytes() == before
    assert events == []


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


@pytest.mark.parametrize("with_user_overlay", [False, True])
def test_a_looping_fallback_does_not_block_other_saves(editor, with_user_overlay):
    # The loader cannot read a looping link either; it must not turn every
    # unrelated YAML save into a 500.
    client, config_dir, user_dir, events = editor
    if with_user_overlay:
        (user_dir / LOCAL).write_text("manual_approval_required: true\n")
    loop = config_dir / LOCAL
    loop.symlink_to(loop.name)
    (config_dir / "outreach.yaml").write_text("a: 1\n")
    resp = _put(client, "outreach.yaml", "a: 2\n")
    assert resp.status_code == 200
    assert (config_dir / "outreach.yaml").read_text() == "a: 2\n"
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
    from genesis.autonomy.cli_policy import (
        evaluate_autonomous_cli_policy,
        load_autonomous_cli_policy,
        policy_defaults,
    )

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
            real = load_autonomous_cli_policy(base_path)
            overlay = overlay_mod._resolve_overlay_path(base_path)
            ours = evaluate_autonomous_cli_policy(
                config_mod._text(base_path), config_mod._text(overlay), policy_defaults(), base_path,
            )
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


# ── Notices follow the gate the loader reads, not the fallback overlay ─────


def test_a_fallback_save_does_not_resolve_a_standing_disable(editor):
    """Base and user overlay leave the gate off; turning it on in the repo
    sibling, which is not read while the user overlay exists, changes nothing
    the loader sees, so the gate-disabled alert must stay open."""
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, config_dir, user_dir, events = editor
    (user_dir / LOCAL).write_text("manual_approval_required: false\n")
    (config_dir / LOCAL).write_text("manual_approval_required: false\n")
    resp = _put(client, LOCAL, "manual_approval_required: true\n")
    assert resp.status_code == 200
    assert load_autonomous_cli_policy(config_dir / BASE).manual_approval_required is False
    assert events == []


def test_a_confirmed_fallback_disable_is_not_announced_as_in_force(editor):
    """The fallback overlay still needs the confirmation, but a confirmed save
    there leaves the gate on: it is announced as a latent disable (in force
    once the user overlay goes), never as turned off, and no standing alert
    is resolved."""
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, config_dir, user_dir, events = editor
    (user_dir / LOCAL).write_text("manual_approval_required: true\n")
    (config_dir / LOCAL).write_text("manual_approval_required: true\n")
    assert _put(client, LOCAL, "manual_approval_required: false\n").status_code == 409
    resp = _put(
        client, LOCAL, "manual_approval_required: false\n", confirm_disable_approval_gate=True
    )
    assert resp.status_code == 200
    assert load_autonomous_cli_policy(config_dir / BASE).manual_approval_required is True
    assert events == ["latent:on"]


def test_base_edit_can_change_only_the_merged_fallback(editor, monkeypatch):
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, config, user, events = editor
    (config / BASE).write_text("7\n")  # Unmergeable base selects environment defaults.
    (user / LOCAL).write_text("manual_approval_required: true\n")
    (config / LOCAL).write_text("manual_approval_required: false\n")

    async def latent(in_force_on, where):
        events.append((in_force_on, where))

    monkeypatch.setattr("genesis.dashboard.routes.config._notify_gate_disabled_latent", latent)
    assert _put(client, BASE, "{}\n").status_code == 409
    assert _put(client, BASE, "{}\n", confirm_disable_approval_gate=True).status_code == 200
    assert events == [(True, "the policy base file with the fallback overlay")]
    assert load_autonomous_cli_policy(config / BASE).manual_approval_required
    (user / LOCAL).unlink()
    assert not load_autonomous_cli_policy(config / BASE).manual_approval_required


def test_a_fallback_disable_with_the_gate_already_off_says_so(editor):
    """The latent notice is worded by the gate's state in force: when the user
    overlay already has it off, it must not claim the gate stays on."""
    client, config_dir, user_dir, events = editor
    (user_dir / LOCAL).write_text("manual_approval_required: false\n")
    (config_dir / LOCAL).write_text("manual_approval_required: true\n")
    resp = _put(
        client, LOCAL, "manual_approval_required: false\n", confirm_disable_approval_gate=True
    )
    assert resp.status_code == 200
    assert events == ["latent:off"]


@pytest.mark.parametrize("in_force_on", [True, False])
@pytest.mark.parametrize("where", ["the policy base file", "the fallback overlay"])
def test_the_latent_notice_is_worded_per_state(monkeypatch, in_force_on, where):
    import asyncio

    import genesis.dashboard.routes.settings as settings_mod

    sent = []

    async def _send(topic, context):
        sent.append((topic, context))

    monkeypatch.setattr(settings_mod, "_send_gate_notice", _send)
    asyncio.run(settings_mod._notify_gate_disabled_latent(in_force_on, where))
    [(topic, context)] = sent
    assert where in topic
    assert f"When {where} determines the approval setting" in context
    assert f"effective approval gate was {'ON' if in_force_on else 'OFF'}" in context


# ── A symlinked gate file keeps the directories it is looked up through ────


def test_the_browser_keeps_the_directory_holding_a_symlinked_overlay(browser, tmp_path):
    """The user overlay is a link to a file outside the config dir: renaming
    the dir that holds the LINK drops the overlay from the loader's search."""
    client, _, user_dir = browser
    outside = tmp_path / "genesis" / "dotfiles"
    outside.mkdir()
    (outside / LOCAL).write_text("manual_approval_required: true\n")
    (user_dir / LOCAL).unlink()
    (user_dir / LOCAL).symlink_to(outside / LOCAL)
    for path in (user_dir, user_dir.parent):
        resp = client.post(
            "/api/genesis/files/rename", json={"path": str(path), "new_name": "moved"}
        )
        assert resp.status_code == 403, path
    assert (user_dir / LOCAL).is_file()
    # the link's target is still protected as well
    resp = client.post(
        "/api/genesis/files/rename", json={"path": str(outside), "new_name": "moved"}
    )
    assert resp.status_code == 403


def test_the_browser_keeps_the_directory_holding_a_linked_config_dir(
    browser, tmp_path, monkeypatch
):
    """The user config dir is itself a link: the directory holding that link is
    on the lookup path too."""
    import genesis._config_overlay as overlay_mod

    client, config_dir, user_dir = browser
    holder = tmp_path / ".genesis" / "holder"
    holder.mkdir()
    (holder / "config").symlink_to(user_dir)
    monkeypatch.setattr(overlay_mod, "_user_config_dir", lambda: holder / "config")
    resp = client.post("/api/genesis/files/rename", json={"path": str(holder), "new_name": "moved"})
    assert resp.status_code == 403
    assert holder.is_dir()


def test_the_browser_follows_a_link_before_going_up(browser, tmp_path):
    """The kernel follows ``link`` in ``link/../x.yaml`` before ``..``; the
    lookup walk must too, or the directory the link points into goes unguarded."""
    client, _, user_dir = browser
    home = tmp_path / ".genesis"
    deep = home / "other" / "deep"
    deep.mkdir(parents=True)
    (home / "other" / LOCAL).write_text("manual_approval_required: true\n")
    (home / "real" / "sub").mkdir(parents=True)
    (home / "real" / "sub" / "link").symlink_to(deep)
    (user_dir / LOCAL).unlink()
    (user_dir / LOCAL).symlink_to(f"../real/sub/link/../{LOCAL}")
    assert (user_dir / LOCAL).is_file()
    resp = client.post("/api/genesis/files/rename", json={"path": str(deep), "new_name": "moved"})
    assert resp.status_code == 403
    assert deep.is_dir()
    assert (user_dir / LOCAL).is_file()


def test_an_upload_never_creates_a_dangling_overlay_target(browser, tmp_path, monkeypatch):
    """A user overlay that is a dangling link into the uploads dir: uploading
    the link's target name would create the overlay and turn the gate off."""
    import io

    import genesis.dashboard.routes.files as files_mod

    client, _, user_dir = browser
    uploads = tmp_path / ".genesis" / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(files_mod, "_UPLOAD_DIR", uploads)
    (user_dir / LOCAL).unlink()
    (user_dir / LOCAL).symlink_to(uploads / LOCAL)
    resp = client.post(
        "/api/genesis/files/upload",
        data={"file": (io.BytesIO(b"manual_approval_required: false\n"), LOCAL)},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 403
    assert not (uploads / LOCAL).exists()
    assert not (user_dir / LOCAL).exists()


def _upload(client, name, body):
    import io

    return client.post(
        "/api/genesis/files/upload",
        data={"file": (io.BytesIO(body), name)},
        content_type="multipart/form-data",
    )


@pytest.mark.parametrize("which", ["user", "repo"])
def test_an_upload_is_judged_on_the_name_it_writes(browser, tmp_path, monkeypatch, which):
    """The upload deduplicates the name after any check: a gate overlay that
    is a dangling link to the ``-1`` name is created by the second upload of
    the first-choice name unless the name actually written is the one judged."""
    import genesis.dashboard.routes.files as files_mod
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, config_dir, user_dir = browser
    uploads = tmp_path / ".genesis" / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(files_mod, "_UPLOAD_DIR", uploads)
    (user_dir / LOCAL).unlink()
    link = (user_dir if which == "user" else config_dir) / LOCAL
    link.symlink_to(uploads / "notes-1.yaml")
    body = b"manual_approval_required: false\n"
    assert _upload(client, "notes.yaml", body).status_code == 200  # notes.yaml itself
    resp = _upload(client, "notes.yaml", body)
    assert resp.status_code == 403
    assert not (uploads / "notes-1.yaml").exists()
    assert load_autonomous_cli_policy(config_dir / BASE).manual_approval_required is True


@pytest.mark.parametrize("points_at", ["overlay", "outside"])
def test_an_upload_never_writes_through_a_planted_link(browser, tmp_path, monkeypatch, points_at):
    """A dangling link planted at the deduplicated name does not "exist", so a
    dedup by ``exists()`` picks it and the save follows it out of the uploads
    dir, onto the gate overlay or anywhere else."""
    import genesis.dashboard.routes.files as files_mod
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, config_dir, user_dir = browser
    uploads = tmp_path / ".genesis" / "uploads"
    uploads.mkdir()
    monkeypatch.setattr(files_mod, "_UPLOAD_DIR", uploads)
    (user_dir / LOCAL).unlink()
    target = user_dir / LOCAL if points_at == "overlay" else tmp_path / "elsewhere.yaml"
    (uploads / "notes.yaml").write_text("a: 1\n")
    (uploads / "notes-1.yaml").symlink_to(target)
    resp = _upload(client, "notes.yaml", b"manual_approval_required: false\n")
    assert resp.status_code in (200, 403)
    assert not target.exists()
    assert (uploads / "notes-1.yaml").is_symlink()
    assert load_autonomous_cli_policy(config_dir / BASE).manual_approval_required is True


def test_a_rename_never_replaces_a_planted_link(browser):
    """The gate check resolves the destination, while ``rename`` replaces the
    destination ENTRY: a dangling link there is not what was judged, so it is
    taken as occupied, never silently replaced."""
    client, config_dir, _ = browser
    link = config_dir / "alias.yaml"
    link.symlink_to(config_dir / "gone.yaml")
    resp = client.post(
        "/api/genesis/files/rename",
        json={"path": str(config_dir / "other.yaml"), "new_name": "alias.yaml"},
    )
    assert resp.status_code == 409
    assert link.is_symlink() and (config_dir / "other.yaml").is_file()


def test_the_editor_writes_the_file_it_judged(editor):
    """A gate file reached through a link is judged as the file it resolves
    to, so that is the file written: replacing the link instead would leave
    the judged file unchanged and announce a change that never happened."""
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, config_dir, user_dir, events = editor
    (user_dir / LOCAL).write_text("manual_approval_required: true\n")
    (config_dir / LOCAL).write_text("manual_approval_required: true\n")
    (config_dir / "alias.yaml").symlink_to(config_dir / LOCAL)
    content = "manual_approval_required: false\n"
    assert _put(client, "alias.yaml", content).status_code == 409
    resp = _put(client, "alias.yaml", content, confirm_disable_approval_gate=True)
    assert resp.status_code == 200
    assert (config_dir / "alias.yaml").is_symlink()
    assert (config_dir / LOCAL).read_text() == content
    assert events == ["latent:on"]
    (user_dir / LOCAL).unlink()
    assert load_autonomous_cli_policy(config_dir / BASE).manual_approval_required is False


@pytest.fixture()
def memory_editor(editor, tmp_path, monkeypatch):
    """The editor, with an auto-memory directory and the gate's base path
    pointed at the test config (the browser helpers read it from there)."""
    import genesis.autonomy.cli_policy as policy_mod
    import genesis.dashboard.routes.config as config_mod

    client, config_dir, user_dir, events = editor
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    (memory_dir / "MEMORY.md").write_text("# index\n")
    monkeypatch.setattr(config_mod, "_MEMORY_DIR", memory_dir)
    monkeypatch.setattr(config_mod, "_IDENTITY_DIR", tmp_path / "identity")
    (tmp_path / "identity").mkdir()
    monkeypatch.setattr(policy_mod, "_CONFIG_PATH", config_dir / BASE)
    return client, config_dir, user_dir, memory_dir, events


def test_a_memory_file_the_overlay_links_to_is_judged_as_a_gate_file(memory_editor):
    """The editor picks its gate check by the file a name resolves to, not by
    the name: a user overlay linked to a memory file is still the overlay."""
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, config_dir, user_dir, memory_dir, events = memory_editor
    (memory_dir / "policy.md").write_text("manual_approval_required: true\n")
    (user_dir / LOCAL).symlink_to(memory_dir / "policy.md")
    off = "manual_approval_required: false\n"
    assert _put(client, "memory/policy.md", off).status_code == 409
    assert load_autonomous_cli_policy(config_dir / BASE).manual_approval_required is True
    resp = _put(client, "memory/policy.md", off, confirm_disable_approval_gate=True)
    assert resp.status_code == 200
    assert (user_dir / LOCAL).is_symlink()
    assert load_autonomous_cli_policy(config_dir / BASE).manual_approval_required is False
    assert events == ["disabled"]


def test_a_memory_file_the_overlay_links_to_is_not_deletable(memory_editor):
    """Deleting the file a user overlay links to leaves the link dangling and
    the base's value in force; the editor refuses, as the browser does."""
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, config_dir, user_dir, memory_dir, _events = memory_editor
    (config_dir / BASE).write_text("manual_approval_required: false\n")
    (memory_dir / "policy.md").write_text("manual_approval_required: true\n")
    (user_dir / LOCAL).symlink_to(memory_dir / "policy.md")
    resp = client.delete("/api/genesis/config-files/memory/policy.md")
    assert resp.status_code == 403
    assert "settings page" in resp.get_json()["error"]
    assert (memory_dir / "policy.md").is_file()
    assert load_autonomous_cli_policy(config_dir / BASE).manual_approval_required is True


def test_a_memory_link_on_the_overlay_chain_is_not_deletable(memory_editor):
    """The link itself is on the loader's lookup chain: trashing it (as a
    link) breaks the overlay even though its target survives."""
    client, config_dir, user_dir, memory_dir, _events = memory_editor
    (memory_dir / "real.md").write_text("manual_approval_required: true\n")
    (memory_dir / "hop.md").symlink_to(memory_dir / "real.md")
    (user_dir / LOCAL).symlink_to(memory_dir / "hop.md")
    resp = client.delete("/api/genesis/config-files/memory/hop.md")
    assert resp.status_code == 403
    assert (memory_dir / "hop.md").is_symlink()


def test_other_memory_files_still_save_and_delete(memory_editor):
    client, _config_dir, _user_dir, memory_dir, events = memory_editor
    (memory_dir / "note.md").write_text("old\n")
    assert _put(client, "memory/note.md", "new\n").status_code == 200
    assert (memory_dir / "note.md").read_text() == "new\n"
    assert events == []


def _gate(config_dir):
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    return load_autonomous_cli_policy(config_dir / BASE).manual_approval_required


def test_an_identity_layer_save_never_replaces_the_overlay(memory_editor, tmp_path):
    """The user overlay links to STEERING.local.md: the layer save replaces
    that file, so it is refused rather than written unjudged."""
    client, config_dir, user_dir, _memory_dir, _events = memory_editor
    identity = tmp_path / "identity"
    (config_dir / BASE).write_text("manual_approval_required: false\n")
    (identity / "STEERING.md").write_text("# Steering\n")
    local = identity / "STEERING.local.md"
    local.write_text("manual_approval_required: true\n")
    (user_dir / LOCAL).symlink_to(local)
    assert _gate(config_dir) is True
    data = client.get("/api/genesis/config-files/STEERING.md").get_json()
    resp = _put(client, "STEERING.md", "# Steering\n\nnew\n", version=data["version"])
    assert resp.status_code == 403
    assert local.read_text() == "manual_approval_required: true\n"
    assert _gate(config_dir) is True


@pytest.mark.parametrize("present", [True, False])
def test_a_browser_identity_layer_save_never_replaces_the_overlay(
    memory_editor, tmp_path, monkeypatch, present
):
    """The file browser's twin: a PUT of STEERING.md saves STEERING.local.md
    through the same layer save, so with the user overlay linked to that file
    (present or dangling) it is refused rather than written unjudged."""
    import genesis.dashboard.routes.files as files_mod

    client, config_dir, user_dir, _memory_dir, _events = memory_editor
    identity = tmp_path / "identity"
    monkeypatch.setattr(files_mod, "_ALLOWED_ROOTS", [identity])
    monkeypatch.setattr(files_mod, "_auth_or_403", lambda: None)
    (config_dir / BASE).write_text("manual_approval_required: false\n")
    (identity / "STEERING.md").write_text("# Steering\n")
    local = identity / "STEERING.local.md"
    if present:
        local.write_text("manual_approval_required: true\n")
    (user_dir / LOCAL).symlink_to(local)
    before = _gate(config_dir)
    data = client.get(f"/api/genesis/files/read?path={identity / 'STEERING.md'}").get_json()
    resp = client.put(
        "/api/genesis/files/write",
        json={
            "path": str(identity / "STEERING.md"),
            "content": data["content"] + "\nmanual_approval_required: false\n",
            "version": data["version"],
        },
    )
    assert resp.status_code == 403
    assert "settings page" in resp.get_json()["error"]
    if present:
        assert local.read_text() == "manual_approval_required: true\n"
    else:
        assert not local.exists()
    assert (user_dir / LOCAL).is_symlink()
    assert _gate(config_dir) is before


def test_creating_an_identity_file_never_creates_the_overlay(memory_editor, tmp_path):
    """A user overlay dangling into the identity dir: creating its target from
    a ``.example`` seed would put a new overlay in force, unjudged."""
    client, config_dir, user_dir, _memory_dir, _events = memory_editor
    identity = tmp_path / "identity"
    (identity / "USER.md.example").write_text("seed\n")
    (user_dir / LOCAL).symlink_to(identity / "USER.md")
    resp = _put(client, "USER.md", "manual_approval_required: false\n")
    assert resp.status_code == 403
    assert not (identity / "USER.md").exists() and _gate(config_dir) is True


@pytest.mark.parametrize("route", ["/api/genesis/settings/surplus", "/api/genesis/surplus/config"])
def test_a_settings_save_never_replaces_a_file_the_overlay_links_to(
    memory_editor, monkeypatch, route
):
    """The settings page judges the gate by domain name; another domain's
    overlay that the gate's user overlay links to is refused, not replaced."""
    client, config_dir, user_dir, _memory_dir, _events = memory_editor
    monkeypatch.setattr("genesis.mcp.health.settings._CONFIG_DIR", config_dir)
    monkeypatch.setattr("genesis.mcp.health.settings._USER_CONFIG_DIR", user_dir)
    (config_dir / BASE).write_text("manual_approval_required: false\n")
    other = user_dir / "surplus.local.yaml"
    other.write_text("manual_approval_required: true\n")
    (user_dir / LOCAL).symlink_to(other)
    assert _gate(config_dir) is True
    resp = client.put(route, json={"manual_approval_required": False})
    assert resp.status_code == 403
    assert other.read_text() == "manual_approval_required: true\n"
    assert _gate(config_dir) is True


@pytest.fixture()
def real_layout(memory_editor, tmp_path, monkeypatch):
    """The production layout: the dir the settings writers create IS the dir
    the gate reads its user overlay from (``~/.genesis/config``), missing here,
    under an install home that exists. ``plant`` puts a dormant repo-side
    overlay link that walks into the missing dir and back out by ``..`` to a
    policy that turns approval off."""
    import genesis._config_overlay as overlay_mod
    import genesis.util.tz as tz_mod
    from genesis.env import _invalidate_local_config

    client, config_dir, _user_dir, _memory_dir, _events = memory_editor
    home = tmp_path / "home"
    install = home / ".genesis"
    install.mkdir(parents=True)
    missing = install / "config"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(overlay_mod, "_user_config_dir", lambda: missing)
    monkeypatch.setattr("genesis.mcp.health.settings._CONFIG_DIR", config_dir)
    monkeypatch.setattr("genesis.mcp.health.settings._USER_CONFIG_DIR", missing)
    # The timezone route: no real clock alignment, and its caches restored.
    monkeypatch.setattr("genesis.dashboard.routes.state._start_clock_alignment", lambda: "started")
    monkeypatch.delenv("USER_TIMEZONE", raising=False)
    monkeypatch.setattr(tz_mod, "_USER_TZ", tz_mod._USER_TZ)
    _invalidate_local_config()
    (install / "policy-off.yaml").write_text("manual_approval_required: false\n")

    def plant():
        (config_dir / LOCAL).symlink_to(f"{missing}/../policy-off.yaml")

    yield client, config_dir, missing, plant
    _invalidate_local_config()


@pytest.mark.parametrize("linked", [True, False])
def test_a_backup_schedule_change_never_creates_a_dir_that_wakes_a_gate_link(
    real_layout, tmp_path, monkeypatch, linked
):
    """The backup page writes a systemd drop-in, creating its directory when
    missing; a dormant gate link through that directory is refused first."""
    import genesis.dashboard.routes.backup as backup_mod

    _client, config_dir, _missing, _plant = real_layout
    dropin_dir = tmp_path / "home" / ".config" / "systemd" / "user" / "genesis-backup.timer.d"
    monkeypatch.setattr(backup_mod, "_TIMER_DROPIN", dropin_dir / "schedule.conf")
    monkeypatch.setattr(backup_mod, "_systemctl", lambda *a, **k: type("R", (), {"returncode": 0})())
    if linked:
        (config_dir / LOCAL).symlink_to(f"{dropin_dir}/../../../../.genesis/policy-off.yaml")
    assert _gate(config_dir) is True
    interval = next(iter(backup_mod._INTERVAL_TO_CALENDAR))
    assert backup_mod._set_timer_schedule(interval) is (not linked)
    assert dropin_dir.exists() is (not linked)
    if linked:
        assert _gate(config_dir) is True
        dropin_dir.mkdir(parents=True)
        assert _gate(config_dir) is False  # the link was live: the refusal mattered


def test_a_timezone_save_never_replaces_a_file_the_overlay_links_to(real_layout):
    """The timezone save replaces genesis.yaml; with the gate's user overlay
    linked to it, the save is refused rather than replacing the overlay."""
    client, config_dir, missing, _plant = real_layout
    missing.mkdir()
    target = missing / "genesis.yaml"
    target.write_text("manual_approval_required: true\n")
    (missing / LOCAL).symlink_to(target)
    (config_dir / BASE).write_text("manual_approval_required: false\n")
    assert _gate(config_dir) is True
    resp = client.post("/api/genesis/settings/timezone", json={"timezone": "Europe/Paris"})
    assert resp.status_code == 403, resp.get_json()
    assert target.read_text() == "manual_approval_required: true\n"
    assert _gate(config_dir) is True


_CREATING_SAVES = [
    ("/api/genesis/settings/surplus", "put", {"enabled": True}),
    ("/api/genesis/surplus/config", "put", {"enabled": True}),
    ("/api/genesis/settings/autonomous_cli_policy", "put", {"manual_approval_required": True}),
    ("/api/genesis/settings/timezone", "post", {"timezone": "Europe/Paris"}),
]


@pytest.mark.parametrize(("route", "method", "payload"), _CREATING_SAVES)
def test_a_save_never_creates_a_config_dir_that_wakes_a_gate_link(
    real_layout, route, method, payload
):
    """Every writer that creates a missing ``~/.genesis/config`` first is
    refused while a dormant gate link walks through it: creating it would turn
    approval off unasked. Judged for the gate's own domain too, since the woken
    link is not what the confirmation step looks at."""
    client, config_dir, missing, plant = real_layout
    plant()
    assert _gate(config_dir) is True
    resp = getattr(client, method)(route, json=payload)
    assert resp.status_code == 403, resp.get_json()
    assert "missing config directory" in resp.get_json()["error"]
    assert not missing.exists()
    assert _gate(config_dir) is True


@pytest.mark.parametrize(("route", "method", "payload"), _CREATING_SAVES)
def test_a_save_still_creates_a_missing_config_dir(real_layout, route, method, payload):
    """The control, and the regression the first form of this check had: the
    user overlay lives in the missing dir, but with no link walking through it
    nothing wakes, so the save creates the dir as it always has."""
    client, config_dir, missing, _plant = real_layout
    resp = getattr(client, method)(route, json=payload)
    assert resp.status_code == 200, resp.get_json()
    assert missing.is_dir()
    assert _gate(config_dir) is True


def test_the_planted_link_really_wakes(real_layout):
    """The protection tests' fixture is live: creating the dir by hand turns
    approval off, which is exactly what the refused saves would have done."""
    _client, config_dir, missing, plant = real_layout
    plant()
    missing.mkdir(parents=True)
    assert _gate(config_dir) is False


def test_a_refused_secrets_lever_save_runs_no_lever_step(real_layout, monkeypatch):
    """Refused before any side effect: the secrets lever's period step never
    runs for a save the created-dir check refuses. The control half shows the
    patched step is the one the route calls."""
    client, config_dir, missing, plant = real_layout
    calls = []

    async def _end(*args, **kwargs):
        calls.append("end")

    async def _apply(*args, **kwargs):
        calls.append("apply")

    settings_mod = "genesis.mcp.health.settings"
    route_mod = "genesis.dashboard.routes.settings"
    monkeypatch.setattr(f"{settings_mod}.end_file_viewer_secrets_period_before_enable", _end)
    monkeypatch.setattr(f"{settings_mod}.apply_file_viewer_secrets_transition", _apply)
    monkeypatch.setattr(f"{route_mod}.has_verified_credential", lambda: True)
    monkeypatch.setattr(f"{route_mod}.file_viewer_secrets_visible", lambda: False)
    plant()
    resp = client.put("/api/genesis/settings/file_viewer_secrets", json={"mode": "on"})
    assert resp.status_code == 403, resp.get_json()
    assert calls == [] and not missing.exists()
    (config_dir / LOCAL).unlink()
    resp = client.put("/api/genesis/settings/file_viewer_secrets", json={"mode": "on"})
    assert resp.status_code == 200, resp.get_json()
    assert calls == ["end", "apply"]


@pytest.mark.parametrize("linked", [True, False])
def test_an_identity_layer_save_never_creates_a_staging_dir_that_wakes_a_gate_link(
    real_layout, tmp_path, linked
):
    """The layer writer stages in ``<identity>/.staging``, created on first use;
    a dormant gate link walking through it is refused before it exists. With no
    link, the save goes through."""
    client, config_dir, _missing, _plant = real_layout
    identity = tmp_path / "identity"
    (identity / "STEERING.md").write_text("# Steering\n")
    (identity / "policy-off.yaml").write_text("manual_approval_required: false\n")
    if linked:
        (config_dir / LOCAL).symlink_to(f"{identity}/.staging/../policy-off.yaml")
    assert _gate(config_dir) is True
    data = client.get("/api/genesis/config-files/STEERING.md").get_json()
    resp = _put(client, "STEERING.md", "# Steering\n\nnew\n", version=data["version"])
    if linked:
        assert resp.status_code == 403, resp.get_json()
        assert "missing staging directory" in resp.get_json()["error"]
        assert not (identity / ".staging").exists()
        assert not (identity / "STEERING.local.md").exists()
        assert _gate(config_dir) is True
        (identity / ".staging").mkdir()  # the link is live: this is what was refused
        assert _gate(config_dir) is False
    else:
        assert resp.status_code == 200, resp.get_json()
        assert "new" in (identity / "STEERING.local.md").read_text()
        assert _gate(config_dir) is True


def test_wakes_gate_judges_only_a_dir_a_lookup_leaves_by_dotdot(real_layout, tmp_path):
    """A created dir is empty, so only a lookup that enters it and leaves by
    ``..`` can change. The user config dir merely HOLDS the user overlay: it
    touches the gate's lookup path, but creating it wakes nothing."""
    from genesis.dashboard._gate_paths import _touches_gate, wakes_gate

    _client, _config_dir, missing, plant = real_layout
    assert _touches_gate(missing) is True
    assert wakes_gate(missing) is False
    assert wakes_gate(missing.parent) is False
    plant()
    assert wakes_gate(missing) is True
    assert wakes_gate(missing / "deeper") is False


def test_wakes_gate_follows_a_link_before_going_up(real_layout, tmp_path):
    """A hop through a link is walked as the kernel walks it: the dir the
    link's own target leaves by ``..`` is judged, not a textual collapse."""
    from genesis.dashboard._gate_paths import wakes_gate

    _client, config_dir, missing, _plant = real_layout
    hop = tmp_path / "hop"
    hop.symlink_to(f"{missing}/sub/../..")
    (config_dir / LOCAL).symlink_to(f"{hop}/policy-off.yaml")
    assert wakes_gate(missing / "sub") is True
    assert wakes_gate(missing) is True


def test_wakes_gate_refuses_what_it_cannot_resolve(real_layout, tmp_path):
    from genesis.dashboard._gate_paths import wakes_gate

    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")
    assert wakes_gate(tmp_path / "a" / "x") is True


def test_other_settings_still_save(memory_editor, monkeypatch):
    client, config_dir, user_dir, _memory_dir, _events = memory_editor
    monkeypatch.setattr("genesis.mcp.health.settings._CONFIG_DIR", config_dir)
    monkeypatch.setattr("genesis.mcp.health.settings._USER_CONFIG_DIR", user_dir)
    assert client.put("/api/genesis/settings/surplus", json={"enabled": True}).status_code == 200
    assert "enabled: true" in (user_dir / "surplus.local.yaml").read_text()


@pytest.mark.parametrize("relpath", [None, "a/b.txt"])
@pytest.mark.parametrize("through_root", [True, False])
def test_an_upload_that_creates_the_uploads_root_is_judged_on_it(
    browser, tmp_path, monkeypatch, relpath, through_root
):
    """A dormant user overlay that runs through a missing uploads root comes
    alive when the first upload creates that root; the root is judged too."""
    import io

    import genesis.dashboard.routes.files as files_mod
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, _, user_dir = browser
    uploads = tmp_path / ".genesis" / "uploads"
    monkeypatch.setattr(files_mod, "_UPLOAD_DIR", uploads)
    (tmp_path / ".genesis" / "policy.yaml").write_text("manual_approval_required: false\n")
    (user_dir / LOCAL).unlink()
    target = "../uploads/../policy.yaml" if through_root else "../elsewhere/../policy.yaml"
    (user_dir / LOCAL).symlink_to(target)
    data = {"file": (io.BytesIO(b"notes\n"), "notes.txt")}
    if relpath:
        data["relpath"] = relpath
    resp = client.post("/api/genesis/files/upload", data=data, content_type="multipart/form-data")
    if through_root:
        assert resp.status_code == 403, resp.get_json()
        assert not uploads.exists()
        assert not (user_dir / LOCAL).exists()
    else:
        assert resp.status_code == 200, resp.get_json()
        assert uploads.is_dir()
    assert load_autonomous_cli_policy().manual_approval_required is True


@pytest.mark.parametrize("through_inbox", [True, False])
def test_a_knowledge_upload_that_creates_the_inbox_is_judged_on_it(
    browser, tmp_path, monkeypatch, through_inbox
):
    """The knowledge upload creates knowledge/inbox on first use; a dormant
    overlay through that missing directory must not come alive."""
    import io
    from unittest.mock import AsyncMock, MagicMock, patch

    import genesis.dashboard.routes.knowledge_upload as upload_routes

    client, _, user_dir = browser
    inbox = tmp_path / ".genesis" / "knowledge" / "inbox"
    monkeypatch.setattr(upload_routes, "_UPLOAD_DIR", inbox)
    (tmp_path / ".genesis" / "policy.yaml").write_text("manual_approval_required: false\n")
    (user_dir / LOCAL).unlink()
    target = "../knowledge/inbox/../../policy.yaml" if through_inbox else "../elsewhere/../policy.yaml"
    (user_dir / LOCAL).symlink_to(target)
    rt = MagicMock()
    rt.is_bootstrapped = True
    with (
        patch("genesis.runtime.GenesisRuntime") as MockRT,
        patch("genesis.db.crud.knowledge_uploads.insert", new_callable=AsyncMock),
    ):
        MockRT.instance.return_value = rt
        resp = client.post(
            "/api/genesis/knowledge/upload",
            data={"file": (io.BytesIO(b"notes\n"), "notes.txt")},
            content_type="multipart/form-data",
        )
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    if through_inbox:
        assert resp.status_code == 403, resp.get_json()
        assert not inbox.exists()
        assert not (user_dir / LOCAL).exists()
    else:
        assert resp.status_code == 200, resp.get_json()
        assert inbox.is_dir()
    assert load_autonomous_cli_policy().manual_approval_required is True


@pytest.mark.parametrize(
    ("layout", "relpath"),
    [("dangling_root", None), ("dangling_root", "a/b.txt"), ("dangling_subdir", "a/b.txt")],
)
def test_an_upload_through_a_dangling_link_is_judged_on_what_mkdir_creates(
    browser, tmp_path, monkeypatch, layout, relpath
):
    """mkdir follows a dangling link and creates its missing target: that
    target, not the link's name, is what is judged."""
    import io

    import genesis.dashboard.routes.files as files_mod
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    client, _, user_dir = browser
    home = tmp_path / ".genesis"
    uploads = home / "uploads"
    monkeypatch.setattr(files_mod, "_UPLOAD_DIR", uploads)
    (home / "policy.yaml").write_text("manual_approval_required: false\n")
    (user_dir / LOCAL).unlink()
    if layout == "dangling_root":
        uploads.symlink_to(home / "xyz")
        created, target = home / "xyz", "../xyz/../policy.yaml"
    else:
        uploads.mkdir()
        (uploads / "a").symlink_to(uploads / "p" / "q")
        created, target = uploads / "p", "../uploads/p/../../policy.yaml"
    (user_dir / LOCAL).symlink_to(target)
    data = {"file": (io.BytesIO(b"notes\n"), "notes.txt")}
    if relpath:
        data["relpath"] = relpath
    resp = client.post("/api/genesis/files/upload", data=data, content_type="multipart/form-data")
    assert resp.status_code == 403, resp.get_json()
    assert not created.exists()
    assert load_autonomous_cli_policy().manual_approval_required is True


def test_a_completed_ingest_never_creates_a_gate_lookup_directory(browser, tmp_path, monkeypatch):
    """Moving an ingested file to knowledge/completed creates that directory
    on first use; through a dormant overlay link it stays in the inbox."""
    import genesis.knowledge.ingest_upload as ingest_mod
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy

    _, _, user_dir = browser
    home = tmp_path / ".genesis"
    completed = home / "knowledge" / "completed"
    monkeypatch.setattr(ingest_mod, "_COMPLETED_DIR", completed)
    (home / "policy.yaml").write_text("manual_approval_required: false\n")
    (user_dir / LOCAL).unlink()
    (user_dir / LOCAL).symlink_to("../knowledge/completed/../../policy.yaml")
    src = home / "inbox-copy" / "u1" / "notes.txt"
    src.parent.mkdir(parents=True)
    src.write_text("notes\n")
    assert ingest_mod._move_to_completed(str(src), "u1") == str(src)
    assert src.exists()
    assert not (home / "knowledge").exists()
    assert load_autonomous_cli_policy().manual_approval_required is True


_LOCKING_SAVES = [
    *_CREATING_SAVES,
    (f"/api/genesis/config-files/{BASE}", "put", {"content": "manual_approval_required: true\n"}),
]


@pytest.mark.parametrize(("route", "method", "payload"), _LOCKING_SAVES)
def test_a_save_never_creates_a_lock_file_a_gate_link_resolves_to(
    real_layout, route, method, payload
):
    """The managed lock creates ``.config-write.lock`` on its first use. A
    dormant gate link resolving to that path would read the new file, so every
    lock-taking save is refused before the lock is taken."""
    from genesis.dashboard._gate_paths import lock_wakes_gate

    client, config_dir, missing, _plant = real_layout
    lock = missing.parent / f".{missing.name}-write.lock"
    (config_dir / LOCAL).symlink_to(lock)
    assert lock_wakes_gate() is True
    resp = getattr(client, method)(route, json=payload)
    assert resp.status_code == 403, resp.get_json()
    assert "configuration lock" in resp.get_json()["error"]
    assert not lock.exists()


@pytest.mark.parametrize(("route", "method", "payload"), _LOCKING_SAVES)
def test_a_save_never_creates_an_install_home_that_wakes_a_gate_link(
    real_layout, tmp_path, monkeypatch, route, method, payload
):
    """The lock also creates the install home when it is missing; a dormant
    link walking through it and back out by ``..`` is refused first."""
    import genesis._config_overlay as overlay_mod
    from genesis.dashboard._gate_paths import lock_wakes_gate

    client, config_dir, _missing, _plant = real_layout
    home = tmp_path / "home2"
    home.mkdir()
    install = home / ".genesis"
    user_dir = install / "config"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(overlay_mod, "_user_config_dir", lambda: user_dir)
    monkeypatch.setattr("genesis.mcp.health.settings._USER_CONFIG_DIR", user_dir)
    (home / "policy-off.yaml").write_text("manual_approval_required: false\n")
    (config_dir / LOCAL).symlink_to(f"{install}/../policy-off.yaml")
    assert _gate(config_dir) is True
    assert lock_wakes_gate() is True
    resp = getattr(client, method)(route, json=payload)
    assert resp.status_code == 403, resp.get_json()
    assert "configuration lock" in resp.get_json()["error"]
    assert not install.exists()
    assert _gate(config_dir) is True


def test_a_fresh_install_still_takes_the_lock(real_layout):
    """The control: with no link, the first save creates the lock as before."""
    from genesis.dashboard._gate_paths import lock_wakes_gate

    client, _config_dir, missing, _plant = real_layout
    lock = missing.parent / f".{missing.name}-write.lock"
    assert not lock.exists()
    assert lock_wakes_gate() is False
    resp = client.put("/api/genesis/settings/surplus", json={"enabled": True})
    assert resp.status_code == 200, resp.get_json()
    assert lock.is_file()


@pytest.mark.parametrize("linked", [True, False])
def test_the_backup_route_refuses_a_waking_schedule_before_any_write(
    real_layout, tmp_path, monkeypatch, linked
):
    """The route answers a waking drop-in dir with 403, before the secrets
    write or any systemctl call; without the link the schedule is written."""
    import genesis.dashboard.routes.backup as backup_mod
    import genesis.dashboard.routes.secrets as secrets_mod

    client, config_dir, _missing, _plant = real_layout
    dropin_dir = tmp_path / "home" / ".config" / "systemd" / "user" / "genesis-backup.timer.d"
    monkeypatch.setattr(backup_mod, "_TIMER_DROPIN", dropin_dir / "schedule.conf")
    calls: list[str] = []
    monkeypatch.setattr(
        backup_mod,
        "_systemctl",
        lambda *a, **k: calls.append("systemctl") or type("R", (), {"returncode": 0})(),
    )
    monkeypatch.setattr(secrets_mod, "_update_secrets_file", lambda updates: calls.append("env"))
    if linked:
        (config_dir / LOCAL).symlink_to(f"{dropin_dir}/../../../../.genesis/policy-off.yaml")
    interval = next(iter(backup_mod._INTERVAL_TO_CALENDAR))
    payload = {"schedule_enabled": True, "schedule_interval": interval}
    if linked:
        # An env field, so a refusal moved below the secrets write would call
        # the writer and fail ``calls == []``. The control stays env-free: the
        # route sets os.environ on success and nothing here restores it.
        payload["repo"] = "https://example.invalid/backups.git"
    resp = client.post("/api/genesis/backup/config", json=payload)
    if linked:
        assert resp.status_code == 403, resp.get_json()
        assert "drop-in" in resp.get_json()["error"]
        assert calls == []
        assert not dropin_dir.exists()
        assert _gate(config_dir) is True
    else:
        assert resp.status_code == 200, resp.get_json()
        assert dropin_dir.is_dir()


def test_the_backup_route_refuses_a_drop_in_the_gate_links_to(real_layout, tmp_path, monkeypatch):
    """A gate link resolving to the drop-in file itself would read the schedule
    once written; the route refuses it before any write."""
    import genesis.dashboard.routes.backup as backup_mod

    client, config_dir, _missing, _plant = real_layout
    dropin_dir = tmp_path / "home" / ".config" / "systemd" / "user" / "genesis-backup.timer.d"
    dropin_dir.mkdir(parents=True)
    dropin = dropin_dir / "schedule.conf"
    monkeypatch.setattr(backup_mod, "_TIMER_DROPIN", dropin)
    monkeypatch.setattr(backup_mod, "_systemctl", lambda *a, **k: type("R", (), {"returncode": 0})())
    (config_dir / LOCAL).symlink_to(dropin)
    interval = next(iter(backup_mod._INTERVAL_TO_CALENDAR))
    resp = client.post(
        "/api/genesis/backup/config",
        json={"schedule_enabled": True, "schedule_interval": interval},
    )
    assert resp.status_code == 403, resp.get_json()
    assert not dropin.exists()
    assert backup_mod._set_timer_schedule(interval) is False
    assert not dropin.exists()


def test_the_backup_route_refuses_a_drop_in_linked_into_the_policy(
    real_layout, tmp_path, monkeypatch
):
    """A drop-in path that is itself a link to the gate's policy file would
    have the schedule written over the policy; the route refuses it."""
    import genesis.dashboard.routes.backup as backup_mod

    client, config_dir, _missing, _plant = real_layout
    dropin_dir = tmp_path / "home" / ".config" / "systemd" / "user" / "genesis-backup.timer.d"
    dropin_dir.mkdir(parents=True)
    dropin = dropin_dir / "schedule.conf"
    dropin.symlink_to(config_dir / BASE)
    before = (config_dir / BASE).read_text()
    monkeypatch.setattr(backup_mod, "_TIMER_DROPIN", dropin)
    monkeypatch.setattr(backup_mod, "_systemctl", lambda *a, **k: type("R", (), {"returncode": 0})())
    interval = next(iter(backup_mod._INTERVAL_TO_CALENDAR))
    resp = client.post(
        "/api/genesis/backup/config",
        json={"schedule_enabled": True, "schedule_interval": interval},
    )
    assert resp.status_code == 403, resp.get_json()
    assert (config_dir / BASE).read_text() == before
