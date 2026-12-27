"""The generic file editor saves CONVERSATION/STEERING into their local layer (#2862).

Other tracked files in a main checkout still save, with a warning; a worktree
or an untracked file saves silently.
"""

from __future__ import annotations

import os
import subprocess

import pytest
from flask import Flask

import genesis.dashboard.routes.config as config_mod
import genesis.dashboard.routes.files as files_mod
from genesis.dashboard.api import blueprint
from genesis.identity.loader import IdentityLoader
from genesis.identity.paths import REPLACE_MARKER, is_replace, read_identity

_SHIPPED = "# Steering\n\n---\n\nshipped rule\n"


def _git_env() -> dict:
    """The environment without GIT_* location variables: `-C` alone does not stop
    an inherited GIT_DIR or GIT_INDEX_FILE from pointing git at the caller's repo."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    for var in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(var)
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True
    repo = tmp_path / "repo"
    identity = repo / "src" / "genesis" / "identity"
    identity.mkdir(parents=True)
    (identity / "STEERING.md").write_text(_SHIPPED)
    (repo / "notes.md").write_text("tracked\n")
    (repo / "loose.md").write_text("untracked\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "src", "notes.md"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.email=t@example.com",
            "-c",
            "user.name=t",
            "commit",
            "-qm",
            "init",
        ],
        check=True,
    )
    monkeypatch.setattr(files_mod, "_ALLOWED_ROOTS", [tmp_path])
    monkeypatch.setattr(config_mod, "_IDENTITY_DIR", identity)
    monkeypatch.setattr(config_mod, "_REPO_ROOT", repo)
    monkeypatch.setattr(
        "genesis.env.genesis_db_path", lambda: tmp_path.parent / "db_area" / "genesis.db"
    )
    return app.test_client(), repo, identity


def _read(client, path):
    return client.get(f"/api/genesis/files/read?path={path}")


def test_steering_reads_resolved_and_saves_into_the_local_layer(env):
    client, _repo, identity = env
    (identity / "STEERING.local.md").write_text("---\n\nlocal rule\n")
    loaders = [IdentityLoader(identity_dir=identity) for _ in range(2)]
    assert all(loader.steering_rules() == ["shipped rule", "local rule"] for loader in loaders)
    data = _read(client, identity / "STEERING.md").get_json()
    assert data["layered"] is True and "local rule" in data["content"]
    resp = client.put(
        "/api/genesis/files/write",
        json={
            "path": str(identity / "STEERING.md"),
            "content": data["content"].rstrip() + "\n\n---\n\nmy rule\n",
            "version": data["version"],
        },
    )
    assert resp.status_code == 200
    assert (identity / "STEERING.md").read_text() == _SHIPPED
    assert "my rule" in read_identity("STEERING.md", identity)
    assert all(loader.steering_rules()[-1] == "my rule" for loader in loaders)
    assert "warning" not in resp.get_json()


def test_a_missing_version_asks_for_a_reload(env):
    client, _repo, identity = env
    resp = client.put(
        "/api/genesis/files/write", json={"path": str(identity / "STEERING.md"), "content": "x\n"}
    )
    assert resp.status_code == 400 and "reload" in resp.get_json()["error"]
    assert (identity / "STEERING.md").read_text() == _SHIPPED


def test_a_stale_version_is_refused(env):
    client, _repo, identity = env
    resp = client.put(
        "/api/genesis/files/write",
        json={"path": str(identity / "STEERING.md"), "content": "x\n", "version": "old"},
    )
    assert resp.status_code == 409


@pytest.mark.parametrize("op", ["delete", "rename_from", "rename_to", "create_shipped_name"])
def test_the_shipped_layer_file_is_not_deleted_renamed_or_recreated(env, op):
    client, repo, identity = env
    shipped = identity / "STEERING.md"
    if op == "delete":
        resp = client.delete(f"/api/genesis/files/delete?path={shipped}")
    elif op == "rename_from":
        resp = client.post(
            "/api/genesis/files/rename", json={"path": str(shipped), "new_name": "OLD.md"}
        )
    elif op == "rename_to":
        (identity / "other.md").write_text("o\n")
        resp = client.post(
            "/api/genesis/files/rename",
            json={"path": str(identity / "other.md"), "new_name": "CONVERSATION.md"},
        )
    else:
        resp = client.post(
            "/api/genesis/files/create",
            json={"path": str(identity / "CONVERSATION.md"), "content": "x\n"},
        )
    assert resp.status_code == 403
    assert shipped.read_text() == _SHIPPED
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"],
        capture_output=True,
        text=True,
    ).stdout
    assert status == ""


@pytest.mark.parametrize("hop", [1, 2, 3])
def test_the_identity_dir_and_its_parents_are_not_renamed(env, hop):
    client, _repo, identity = env
    source = identity
    for _ in range(hop - 1):
        source = source.parent
    resp = client.post("/api/genesis/files/rename", json={"path": str(source), "new_name": "moved"})
    assert resp.status_code == 403
    assert (identity / "STEERING.md").read_text() == _SHIPPED


def test_the_warning_ignores_a_browser_written_fsmonitor(env, tmp_path):
    client, repo, _identity = env
    marker = tmp_path / "fsmonitor-ran"
    subprocess.run(["git", "-C", str(repo), "config", "core.fsmonitor", f"touch {marker}"], check=True)
    resp = client.put(
        "/api/genesis/files/write", json={"path": str(repo / "notes.md"), "content": "edited\n"}
    )
    assert resp.status_code == 200 and "warning" in resp.get_json()
    assert not marker.exists()


def test_a_save_equal_to_head_gives_no_warning(env):
    client, repo, _identity = env
    resp = client.put(
        "/api/genesis/files/write", json={"path": str(repo / "notes.md"), "content": "tracked\n"}
    )
    assert resp.status_code == 200 and "warning" not in resp.get_json()


def test_another_clone_gives_no_warning(env, tmp_path):
    client, repo, _identity = env
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(repo), str(other)], check=True)
    resp = client.put(
        "/api/genesis/files/write", json={"path": str(other / "notes.md"), "content": "e\n"}
    )
    assert resp.status_code == 200 and "warning" not in resp.get_json()


@pytest.mark.parametrize("op", ["write", "create", "rename"])
def test_a_local_layer_is_not_touched_directly(env, op):
    client, _repo, identity = env
    local = identity / "STEERING.local.md"
    if op == "write":
        local.write_text("---\n\nr\n")
        resp = client.put("/api/genesis/files/write", json={"path": str(local), "content": "x\n"})
    elif op == "create":
        resp = client.post("/api/genesis/files/create", json={"path": str(local), "content": "x\n"})
    else:
        (identity / "other.md").write_text("o\n")
        resp = client.post(
            "/api/genesis/files/rename",
            json={"path": str(identity / "other.md"), "new_name": "STEERING.local.md"},
        )
    assert resp.status_code == 403


def test_a_tracked_file_in_a_main_checkout_saves_with_a_warning(env):
    client, repo, _identity = env
    resp = client.put(
        "/api/genesis/files/write", json={"path": str(repo / "notes.md"), "content": "edited\n"}
    )
    assert resp.status_code == 200
    assert "next deploy refuses" in resp.get_json()["warning"]
    assert (repo / "notes.md").read_text() == "edited\n"


def test_an_untracked_file_saves_without_a_warning(env):
    client, repo, _identity = env
    resp = client.put(
        "/api/genesis/files/write", json={"path": str(repo / "loose.md"), "content": "e\n"}
    )
    assert resp.status_code == 200 and "warning" not in resp.get_json()


def test_a_worktree_file_saves_without_a_warning(env, tmp_path):
    client, repo, _identity = env
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)
    resp = client.put(
        "/api/genesis/files/write", json={"path": str(wt / "notes.md"), "content": "e\n"}
    )
    assert resp.status_code == 200 and "warning" not in resp.get_json()


def test_a_worktree_steering_file_is_edited_in_place(env, tmp_path):
    """Only the server's own identity directory is layered; a worktree edits its tracked copy."""
    client, repo, _identity = env
    wt = tmp_path / "wt2"
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", str(wt)], check=True)
    target = wt / "src" / "genesis" / "identity" / "STEERING.md"
    resp = client.put(
        "/api/genesis/files/write", json={"path": str(target), "content": "wt edit\n"}
    )
    assert resp.status_code == 200
    assert target.read_text() == "wt edit\n"


def test_a_save_runs_no_filter_the_repository_configures(env, tmp_path):
    """The file browser can write .git/config and .gitattributes; the tracked-file
    check must not run a clean filter they name (git status would)."""
    client, repo, _identity = env
    marker = tmp_path / "filter-ran"
    (repo / ".gitattributes").write_text("*.md filter=probe\n")
    subprocess.run(
        ["git", "-C", str(repo), "config", "filter.probe.clean", f"sh -c 'touch {marker}; cat'"],
        check=True, env=_git_env(),
    )
    resp = client.put(
        "/api/genesis/files/write", json={"path": str(repo / "notes.md"), "content": "changed\n"}
    )
    assert resp.status_code == 200
    assert "warning" in resp.get_json()
    assert not marker.exists(), "a dashboard save ran a repository-configured filter"


def test_a_layered_download_is_the_resolved_text(env):
    client, _repo, identity = env
    (identity / "STEERING.local.md").write_text("---\n\nlocal rule\n")
    resp = client.get(f"/api/genesis/files/download?path={identity / 'STEERING.md'}")
    assert resp.status_code == 200
    assert resp.get_data(as_text=True) == read_identity("STEERING.md", identity)
    assert 'filename="STEERING.md"' in resp.headers["Content-Disposition"]


def test_a_layer_saves_when_only_the_local_file_exists(env):
    client, _repo, identity = env
    (identity / "STEERING.md").unlink()
    (identity / "STEERING.local.md").write_text("---\n\nonly local\n")
    data = _read(client, identity / "STEERING.md").get_json()
    resp = client.put(
        "/api/genesis/files/write",
        json={
            "path": str(identity / "STEERING.md"),
            "content": data["content"].rstrip() + "\n\n---\n\nmore\n",
            "version": data["version"],
        },
    )
    assert resp.status_code == 200, resp.get_json()
    assert "more" in read_identity("STEERING.md", identity)


def test_a_raw_local_layer_opens_read_only(env):
    client, _repo, identity = env
    (identity / "STEERING.local.md").write_text("---\n\nlocal rule\n")
    data = _read(client, identity / "STEERING.local.md").get_json()
    assert data["writable"] is False


def test_an_oversized_layered_read_is_refused_like_any_file(env):
    client, _repo, identity = env
    (identity / "STEERING.local.md").write_text("---\n\n" + "x" * (files_mod._MAX_FILE_SIZE + 10))
    assert _read(client, identity / "STEERING.md").status_code == 413


def _save_as_read(client, identity, content=None):
    data = _read(client, identity / "STEERING.md").get_json()
    return client.put(
        "/api/genesis/files/write",
        json={
            "path": str(identity / "STEERING.md"),
            "content": data["content"] if content is None else content,
            "version": data["version"],
        },
    )


def test_an_unchanged_save_writes_nothing(env):
    client, _repo, identity = env
    local = identity / "STEERING.local.md"
    local.write_text("---\n\nlocal rule\n")
    before = local.stat()
    resp = _save_as_read(client, identity)
    assert resp.status_code == 200, resp.get_json()
    after = local.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_a_local_only_replace_layer_stays_a_replace(env):
    client, _repo, identity = env
    (identity / "STEERING.md").unlink()
    local = identity / "STEERING.local.md"
    local.write_text(f"{REPLACE_MARKER}\nmy own rules\n")
    data = _read(client, identity / "STEERING.md").get_json()
    resp = _save_as_read(client, identity, data["content"].rstrip() + "\n\nmore\n")
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["replaced"] is True
    assert is_replace(local.read_text())
    # The shipped file's return does not bring its rules back in.
    (identity / "STEERING.md").write_text(_SHIPPED)
    assert _SHIPPED.strip() not in read_identity("STEERING.md", identity)
