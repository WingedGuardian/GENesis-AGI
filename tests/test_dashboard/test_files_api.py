"""Tests for the file browser upload and download endpoints."""

from __future__ import annotations

import os
import subprocess
from io import BytesIO
from pathlib import Path

import pytest
from flask import Flask

import genesis.dashboard.routes.files as files_mod
from genesis.dashboard.api import blueprint
from genesis.session_awareness.zero_drop_git import scrubbed_git_env


@pytest.fixture()
def app(tmp_path):
    """Create a test Flask app with allowed roots pointing to tmp_path."""
    app = Flask(__name__)
    app.register_blueprint(blueprint)
    app.config["TESTING"] = True

    # Patch allowed roots AND the uploads dir to use tmp_path, so upload tests
    # never touch the real ~/.genesis/uploads.

    original_roots = files_mod._ALLOWED_ROOTS
    original_upload = files_mod._UPLOAD_DIR
    files_mod._ALLOWED_ROOTS = [tmp_path]
    files_mod._UPLOAD_DIR = tmp_path / "uploads"

    # Move the isolated database OUT of the allowed root.
    #
    # conftest's autouse `_isolate_genesis_db_path` points genesis_db_path() at
    # `tmp_path / "isolated-genesis.db"`, and this fixture makes `tmp_path` the
    # allowed root — so without this, the allowed root IS the database's
    # directory and every file in it is correctly refused, failing tests that
    # have nothing to do with databases. Park it in a sibling directory so the
    # two concerns stop overlapping; tests that want the database-area rule
    # exercised point at `db_area` explicitly.
    mp = pytest.MonkeyPatch()
    mp.setattr("genesis.env.genesis_db_path", lambda: tmp_path.parent / "db_area" / "genesis.db")

    yield app

    mp.undo()
    files_mod._ALLOWED_ROOTS = original_roots
    files_mod._UPLOAD_DIR = original_upload


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.mark.parametrize("via_alias", [False, True])
def test_git_metadata_mutations_are_refused(client, tmp_path, via_alias):
    metadata = tmp_path / "nested" / ".git"
    metadata.mkdir(parents=True)
    existing = metadata / "config"
    existing.write_text("fixture")
    parent = metadata
    if via_alias:
        parent = tmp_path / "alias"
        parent.symlink_to(metadata, target_is_directory=True)
    path = str(parent / "config")
    base = "/api/genesis/files"
    for response in (
        client.put(f"{base}/write", json={"path": path, "content": "changed"}),
        client.post(f"{base}/create", json={"path": str(parent / "new"), "content": "new"}),
        client.post(f"{base}/create", json={"path": str(parent / "folder"), "is_dir": True}),
        client.post(f"{base}/rename", json={"path": path, "new_name": "different"}),
        client.delete(f"{base}/delete", query_string={"path": path}),
    ):
        assert response.status_code == 403
        assert "git metadata" in response.get_json()["error"].lower()
    assert existing.read_text() == "fixture"
    assert list(metadata.iterdir()) == [existing]


def test_file_browser_refuses_worktree_marker_and_ancestor_rename(client, tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    marker = worktree / ".git"
    marker.write_text("fixture")
    ordinary = tmp_path / "note"
    ordinary.write_text("fixture")
    path = "/api/genesis/files/rename"
    for source, name in (
        (worktree, "moved"), (marker, "moved"), (ordinary, ".git"), (ordinary, ".gitattributes"),
    ):
        assert client.post(path, json={"path": str(source), "new_name": name}).status_code == 403
    assert marker.read_text() == "fixture"
    assert client.post(path, json={"path": str(ordinary), "new_name": "other.git"}).status_code == 200


def test_file_browser_protects_a_separate_git_directory(client, tmp_path, monkeypatch):
    container = files_mod._UPLOAD_DIR / "package"
    container.mkdir(parents=True)
    metadata = container / "project-admin"
    worktree = tmp_path / "checkout"
    _git("init", "-q", f"--separate-git-dir={metadata}", str(worktree))
    monkeypatch.setenv("GIT_COMMON_DIR", str(tmp_path / "unrelated-git-directory"))
    stored = metadata / "config"
    original = stored.read_bytes()
    alias = files_mod._UPLOAD_DIR / "alias"
    alias.symlink_to(metadata, target_is_directory=True)
    base = "/api/genesis/files"
    for parent in (metadata, alias):
        target = str(parent / "config")
        for response in (
            client.put(f"{base}/write", json={"path": target, "content": "changed"}),
            client.post(f"{base}/create", json={"path": str(parent / "new"), "content": "new"}),
            client.post(f"{base}/rename", json={"path": target, "new_name": "moved"}),
            client.delete(f"{base}/delete", query_string={"path": target}),
        ):
            assert response.status_code == 403
            assert "git metadata" in response.get_json()["error"].lower()
    assert client.post(f"{base}/rename", json={"path": str(container), "new_name": "moved"}).status_code == 403
    assert client.post(f"{base}/upload", data={
        "file": (BytesIO(b"fixture"), "note.txt"), "relpath": "alias/subdir/note.txt",
    }).status_code == 403
    assert stored.read_bytes() == original
    assert not (metadata / "new").exists()
    assert not (metadata / "subdir").exists()

    ordinary = worktree / "HEAD"
    ordinary.write_text("regular document")
    outward = metadata / "outward"
    outward.symlink_to(ordinary)
    assert client.put(f"{base}/write", json={"path": str(outward), "content": "changed"}).status_code == 403
    assert ordinary.read_text() == "regular document"
    assert client.put(f"{base}/write", json={"path": str(ordinary), "content": "updated"}).status_code == 200
    assert ordinary.read_text() == "updated"


def test_fixture_git_init_ignores_an_inherited_git_dir(tmp_path, monkeypatch):
    """With GIT_DIR pointing at a developer checkout, an unscrubbed fixture
    ``git init --separate-git-dir`` relocates THAT checkout's metadata into the
    fixture (and teardown deletes it). _git scrubs the environment, so the
    control repository stays intact and only the fixture is created."""
    control = tmp_path / "control"
    _git("init", "-q", str(control))
    monkeypatch.setenv("GIT_DIR", str(control / ".git"))
    metadata = tmp_path / "fixture-admin"
    worktree = tmp_path / "fixture"
    _git("init", "-q", f"--separate-git-dir={metadata}", str(worktree))
    assert (control / ".git").is_dir()
    assert (metadata / "HEAD").exists()
    assert (worktree / ".git").is_file()


def test_ordinary_git_lookalike_does_not_block_parent_rename(client, tmp_path):
    source = tmp_path / "plain"
    resemble = source / "folder"
    (resemble / "objects").mkdir(parents=True)
    (resemble / "refs").mkdir()
    (resemble / "HEAD").write_text("regular document")
    response = client.post("/api/genesis/files/rename", json={"path": str(source), "new_name": "moved"})
    assert response.status_code == 200
    assert (tmp_path / "moved/folder/HEAD").read_text() == "regular document"


def _git(*args, cwd=None):
    """Run a fixture Git command with a fixed identity and no global hooks.

    ``scrubbed_git_env()`` drops repository-selection overrides (``GIT_DIR``
    and kin): with one inherited from a developer checkout, a fixture
    ``git init --separate-git-dir`` would relocate THAT checkout's metadata
    into the fixture instead of creating the fixture's own, and teardown
    would then delete it."""
    subprocess.run(
        ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "core.hooksPath=/dev/null", "-c", "protocol.file.allow=always", *args],
        cwd=cwd, check=True, capture_output=True, env=scrubbed_git_env(),
    )


def _assert_git_mutations_refused(
    client, target: Path, *, rename_container: Path | None = None, inside_admin: bool = True,
):
    """Every mutating route refuses *target* (an existing file).

    *inside_admin*: *target* lies in an administrative directory, so creating a
    sibling of it is refused too. False for a worktree's `.git` marker FILE,
    whose siblings are ordinary working-tree content.
    """
    original = target.read_bytes()
    base = "/api/genesis/files"
    requests = [
        client.put(f"{base}/write", json={"path": str(target), "content": "changed"}),
        client.post(f"{base}/rename", json={"path": str(target), "new_name": "moved"}),
        client.delete(f"{base}/delete", query_string={"path": str(target)}),
    ]
    if inside_admin:
        requests.append(
            client.post(f"{base}/create", json={"path": str(target.parent / "new"), "content": "new"})
        )
    for response in requests:
        assert response.status_code == 403, response.get_json()
        assert "git metadata" in response.get_json()["error"].lower()
    if rename_container is not None:
        response = client.post(f"{base}/rename", json={"path": str(rename_container), "new_name": "moved"})
        assert response.status_code == 403, response.get_json()
    assert target.read_bytes() == original
    if inside_admin:
        assert not (target.parent / "new").exists()


def test_linked_worktree_admin_directory_is_protected(client, tmp_path):
    """A `.git` FILE redirects to an administrative directory with no `.git` in its path."""
    container = tmp_path / "container"
    container.mkdir()
    admin = container / "project-admin"
    _git("init", "-q", f"--separate-git-dir={admin}", str(tmp_path / "main"))
    _git("commit", "-q", "--allow-empty", "-m", "fixture", cwd=tmp_path / "main")
    _git("worktree", "add", "-q", str(tmp_path / "linked"), cwd=tmp_path / "main")
    marker = tmp_path / "linked" / ".git"
    assert marker.is_file()
    linked_admin = Path(marker.read_text().split("gitdir:", 1)[1].strip())
    assert ".git" not in linked_admin.parts and linked_admin.is_relative_to(admin)
    _assert_git_mutations_refused(client, linked_admin / "HEAD", rename_container=container)
    _assert_git_mutations_refused(client, marker, inside_admin=False)
    ordinary = tmp_path / "linked" / "notes.txt"
    ordinary.write_text("content")
    assert client.put("/api/genesis/files/write", json={"path": str(ordinary), "content": "x"}).status_code == 200


def test_submodule_git_directory_is_protected(client, tmp_path):
    """A submodule's gitdir lives under the superproject's administrative directory."""
    _git("init", "-q", str(tmp_path / "source"))
    _git("commit", "-q", "--allow-empty", "-m", "fixture", cwd=tmp_path / "source")
    admin = tmp_path / "super-admin"
    _git("init", "-q", f"--separate-git-dir={admin}", str(tmp_path / "super"))
    _git("submodule", "add", "-q", str(tmp_path / "source"), "child", cwd=tmp_path / "super")
    module_admin = admin / "modules" / "child"
    assert (module_admin / "config").is_file()
    _assert_git_mutations_refused(client, module_admin / "config", rename_container=admin / "modules")
    _assert_git_mutations_refused(client, tmp_path / "super" / "child" / ".git", inside_admin=False)


@pytest.mark.parametrize("kind", ["dotgit", "separate"])
def test_file_symlink_into_git_metadata_is_refused(client, tmp_path, kind):
    """A link to one metadata FILE, not a directory, is judged by its target."""
    if kind == "dotgit":
        _git("init", "-q", str(tmp_path / "repo"))
        config = tmp_path / "repo" / ".git" / "config"
    else:
        _git("init", "-q", f"--separate-git-dir={tmp_path / 'admin'}", str(tmp_path / "repo"))
        config = tmp_path / "admin" / "config"
    link = tmp_path / "innocent.txt"
    link.symlink_to(config)
    original = config.read_bytes()
    base = "/api/genesis/files"
    for response in (
        client.put(f"{base}/write", json={"path": str(link), "content": "changed"}),
        client.delete(f"{base}/delete", query_string={"path": str(link)}),
    ):
        assert response.status_code == 403
        assert "git metadata" in response.get_json()["error"].lower()
    assert config.read_bytes() == original


def _git_cannot_answer(monkeypatch, mode):
    """Make any `git` the route might run unable to confirm anything.

    The route no longer runs Git, so this guards against re-introducing a Git probe.
    """
    real_run = subprocess.run

    def run(args, *a, **k):
        if args and args[0] == "git":
            if mode == "missing":
                raise FileNotFoundError("git")
            if mode == "timeout":
                raise subprocess.TimeoutExpired(args, 2)
            return subprocess.CompletedProcess(args, 128)
        return real_run(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize("mode", ["missing", "timeout", "nonzero"])
def test_git_directory_is_protected_when_git_cannot_answer(client, tmp_path, monkeypatch, mode):
    """Protection never depends on a Git process confirming the directory.

    Guards against re-introducing a Git probe: the route runs no Git today.
    """
    container = tmp_path / "container"
    container.mkdir()
    admin = container / "project-admin"
    _git("init", "-q", f"--separate-git-dir={admin}", str(tmp_path / "checkout"))
    _git_cannot_answer(monkeypatch, mode)
    _assert_git_mutations_refused(client, admin / "config", rename_container=container)


def test_ordinary_lookalike_stays_writable_when_git_declines_it(client, tmp_path):
    """A READABLE HEAD that is plainly not a HEAD is an ordinary directory."""
    resemble = tmp_path / "folder"
    (resemble / "objects").mkdir(parents=True)
    (resemble / "refs").mkdir()
    (resemble / "HEAD").write_text("regular document")
    (resemble / "notes.txt").write_text("content")
    response = client.put(
        "/api/genesis/files/write", json={"path": str(resemble / "notes.txt"), "content": "updated"},
    )
    assert response.status_code == 200
    assert (resemble / "notes.txt").read_text() == "updated"


@pytest.mark.parametrize("head", [
    pytest.param(
        "unreadable",
        marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file"),
    ),
    "directory",
    "fifo",
    "link-to-text",
])
def test_git_directory_with_unreadable_head_is_protected(client, tmp_path, head):
    """A HEAD that cannot be read as a plain non-HEAD file is not proof of a lookalike.

    Real Git exits 128 when it cannot read HEAD. A directory or a FIFO called
    HEAD is not a regular file (an empty read from a writerless FIFO would
    otherwise look like ordinary text), and a link is refused rather than
    followed, even when it lands on a readable file of ordinary text.
    """
    container = tmp_path / "container"
    container.mkdir()
    admin = container / "project-admin"
    _git("init", "-q", f"--separate-git-dir={admin}", str(tmp_path / "checkout"))
    head_path = admin / "HEAD"
    if head == "unreadable":
        head_path.chmod(0)
    else:
        head_path.unlink()
        if head == "directory":
            head_path.mkdir()
        elif head == "fifo":
            os.mkfifo(head_path)
        else:
            ordinary = tmp_path / "ordinary.txt"
            ordinary.write_text("regular document")
            head_path.symlink_to(ordinary)
    try:
        _assert_git_mutations_refused(client, admin / "config", rename_container=container)
    finally:
        if head == "unreadable":
            head_path.chmod(0o644)


@pytest.mark.parametrize("head", [
    b"ABCDEF0123456789ABCDEF0123456789ABCDEF01\n",  # uppercase object id
    b"ref:\nrefs/heads/main\n",  # whitespace after `ref:` includes a newline
    b"ref:refs/heads/main\n",  # no space at all
    b"0123456789abcdef0123456789abcdef01234567 trailing data\n",  # Git reads only the id
    b"0123456789abcdef" * 4 + b"\n",  # SHA-256 length
])
def test_every_head_form_git_accepts_is_protected(client, tmp_path, monkeypatch, head):
    """Every HEAD content Git's own check accepts marks the directory as Git state.

    Git is made unable to confirm anything, so the HEAD reading alone decides;
    the route runs no Git today, so that part guards against re-introducing a Git probe.
    """
    container = tmp_path / "container"
    container.mkdir()
    admin = container / "project-admin"
    _git("init", "-q", f"--separate-git-dir={admin}", str(tmp_path / "checkout"))
    (admin / "HEAD").write_bytes(head)
    _git_cannot_answer(monkeypatch, "nonzero")
    _assert_git_mutations_refused(client, admin / "config", rename_container=container)


@pytest.mark.parametrize("entry", ["objects-link", "refs-link", "refs-file"])
def test_admin_directory_with_unusual_layout_entries_is_protected(client, tmp_path, entry):
    """`objects`/`refs` count by PRESENCE, whatever their type.

    The measured sequence: `objects` is a link to a store beside the directory,
    the store is renamed away, and the link dangles. A type check that follows
    links then stopped seeing the directory at all. An executable regular file
    called `refs` is another layout Git's own access check accepts.
    """
    container = tmp_path / "container"
    container.mkdir()
    admin = container / "project-admin"
    _git("init", "-q", f"--separate-git-dir={admin}", str(tmp_path / "checkout"))
    name = entry.split("-")[0]
    if entry.endswith("-link"):
        (admin / name).rename(container / f"shared-{name}")
        (admin / name).symlink_to(Path("..") / f"shared-{name}", target_is_directory=True)
        (container / f"shared-{name}").rename(container / "renamed-away")
        assert not (admin / name).exists() and (admin / name).is_symlink()
    else:
        (admin / name).rename(container / "real-refs")
        (admin / name).write_text("")
        (admin / name).chmod(0o755)
    _assert_git_mutations_refused(client, admin / "config")


def test_allowed_root_inside_an_admin_directory_is_refused(client, tmp_path, monkeypatch):
    """An ancestor ABOVE the allowed root that is a Git directory still counts."""
    admin = tmp_path / "project-admin"
    _git("init", "-q", f"--separate-git-dir={admin}", str(tmp_path / "checkout"))
    root = admin / "info" / "x"
    root.mkdir(parents=True)
    target = root / "notes.txt"
    target.write_text("content")
    monkeypatch.setattr(files_mod, "_ALLOWED_ROOTS", [root])
    _assert_git_mutations_refused(client, target)


def test_git_marker_inspection_error_refuses_mutation(client, tmp_path, monkeypatch):
    target = tmp_path / "regular.txt"
    target.write_text("original")
    lstat = Path.lstat

    def unreadable(self):
        if self == tmp_path / "HEAD":
            raise PermissionError("unreadable layout")
        return lstat(self)

    monkeypatch.setattr(Path, "lstat", unreadable)
    response = client.put("/api/genesis/files/write", json={"path": str(target), "content": "changed"})
    assert response.status_code == 403
    assert target.read_text() == "original"


@pytest.mark.parametrize("database_under_allowed_root", [False, True])
def test_unavailable_unrelated_root_does_not_block_regular_write(client, tmp_path, monkeypatch, database_under_allowed_root):
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    target = tmp_path / "ordinary.txt"
    target.write_text("original")
    with monkeypatch.context() as isolated:
        isolated.setattr(files_mod, "_ALLOWED_ROOTS", [tmp_path, loop])
        if database_under_allowed_root:
            isolated.setattr("genesis.env.genesis_db_path", lambda: tmp_path / "data" / "genesis.db")
        response = client.put("/api/genesis/files/write", json={"path": str(target), "content": "updated"})
    assert response.status_code == 200
    assert target.read_text() == "updated"


def test_folder_upload_cannot_follow_alias_into_git_metadata(client, tmp_path):
    root = files_mod._UPLOAD_DIR
    root.mkdir(parents=True, exist_ok=True)
    metadata = root / ".git"
    metadata.mkdir()
    (root / "alias").symlink_to(metadata, target_is_directory=True)
    response = client.post("/api/genesis/files/upload", data={
        "file": (BytesIO(b"fixture"), "note.txt"),
        "relpath": "alias/new/note.txt",
    })
    assert response.status_code == 403
    assert list(metadata.iterdir()) == []


def test_folder_upload_keeps_lexical_path_for_allowed_alias(client):
    root = files_mod._UPLOAD_DIR
    actual = root / "content-directory"
    actual.mkdir(parents=True)
    (root / "alias").symlink_to(actual, target_is_directory=True)
    response = client.post("/api/genesis/files/upload", data={
        "file": (BytesIO(b"fixture"), "note.txt"),
        "relpath": "alias/note.txt",
    })
    assert response.status_code == 200
    assert response.get_json()["path"] == str(root / "alias" / "note.txt")
    assert response.get_json()["filename"] == "alias/note.txt"
    assert response.get_json()["size"] == len(b"fixture")
    assert (actual / "note.txt").read_bytes() == b"fixture"


def test_rename_preserves_an_existing_dangling_destination_link(client, tmp_path):
    source = tmp_path / "original"
    source.write_text("fixture")
    target = tmp_path / "occupied"
    target.symlink_to(tmp_path / "missing")
    response = client.post("/api/genesis/files/rename", json={
        "path": str(source), "new_name": target.name,
    })
    assert response.status_code == 409
    assert source.read_text() == "fixture" and target.is_symlink()


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a directory without read permission")
def test_upload_can_deduplicate_in_a_write_search_only_directory(client):
    directory = files_mod._UPLOAD_DIR
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "note.txt").write_text("existing")
    directory.chmod(0o300)
    try:
        response = client.post("/api/genesis/files/upload", data={"file": (BytesIO(b"new"), "note.txt")})
    finally:
        directory.chmod(0o700)
    assert response.status_code == 200
    assert response.get_json()["filename"] == "note-1.txt"
    assert (directory / "note.txt").read_text() == "existing"
    assert (directory / "note-1.txt").read_bytes() == b"new"


def test_upload_deduplicates_past_a_dangling_link(client, tmp_path):
    """A dangling link occupies its name: deduplication must not follow it."""
    directory = files_mod._UPLOAD_DIR
    directory.mkdir(parents=True, exist_ok=True)
    missing = tmp_path / "missing-target"
    (directory / "note.txt").symlink_to(missing)
    response = client.post("/api/genesis/files/upload", data={"file": (BytesIO(b"new"), "note.txt")})
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["filename"] == "note-1.txt"
    assert (directory / "note.txt").is_symlink() and not missing.exists()
    assert (directory / "note-1.txt").read_bytes() == b"new"


def test_download_valid_file(client, tmp_path):
    """Download a file that exists within allowed roots."""
    test_file = tmp_path / "hello.txt"
    test_file.write_text("hello world")

    resp = client.get(f"/api/genesis/files/download?path={test_file}")
    assert resp.status_code == 200
    assert resp.data == b"hello world"
    assert "attachment" in resp.headers.get("Content-Disposition", "")
    assert "hello.txt" in resp.headers.get("Content-Disposition", "")


def test_download_missing_path_param(client):
    """Download without path parameter returns 400."""
    resp = client.get("/api/genesis/files/download")
    assert resp.status_code == 400


def test_download_nonexistent_file(client, tmp_path):
    """Download a file that does not exist returns 404."""
    resp = client.get(f"/api/genesis/files/download?path={tmp_path / 'nope.txt'}")
    assert resp.status_code == 404


def test_download_blocked_file(client, tmp_path):
    """Download a blocked filename (secrets.env) returns 403."""
    blocked = tmp_path / "secrets.env"
    blocked.write_text("SECRET=abc")

    resp = client.get(f"/api/genesis/files/download?path={blocked}")
    assert resp.status_code == 403


def test_download_path_traversal(client, tmp_path):
    """Path traversal outside allowed roots returns 403."""
    resp = client.get("/api/genesis/files/download?path=/etc/passwd")
    assert resp.status_code == 403


def test_download_directory(client, tmp_path):
    """Attempting to download a directory returns 404 (not a file)."""
    subdir = tmp_path / "subdir"
    subdir.mkdir()

    resp = client.get(f"/api/genesis/files/download?path={subdir}")
    assert resp.status_code == 404


def test_download_binary_file(client, tmp_path):
    """Download a binary file preserves content exactly."""
    binary_content = bytes(range(256))
    test_file = tmp_path / "data.bin"
    test_file.write_bytes(binary_content)

    resp = client.get(f"/api/genesis/files/download?path={test_file}")
    assert resp.status_code == 200
    assert resp.data == binary_content
    assert resp.content_type == "application/octet-stream"


def test_download_too_large(client, tmp_path):
    """Files exceeding the upload size limit return 413."""

    original_limit = files_mod._MAX_UPLOAD_SIZE
    files_mod._MAX_UPLOAD_SIZE = 100  # 100 bytes for testing
    try:
        big_file = tmp_path / "big.txt"
        big_file.write_bytes(b"x" * 200)

        resp = client.get(f"/api/genesis/files/download?path={big_file}")
        assert resp.status_code == 413
    finally:
        files_mod._MAX_UPLOAD_SIZE = original_limit


def test_download_symlink_to_blocked(client, tmp_path):
    """Symlink to a blocked file is still blocked (resolve follows symlinks)."""
    blocked = tmp_path / "secrets.env"
    blocked.write_text("SECRET=abc")
    link = tmp_path / "sneaky.txt"
    link.symlink_to(blocked)

    resp = client.get(f"/api/genesis/files/download?path={link}")
    assert resp.status_code == 403


# ── Upload endpoint ───────────────────────────────────────────────────


def _post_upload(client, content: bytes, filename: str, relpath: str | None = None):
    """Helper to POST a multipart file upload, optionally with a relpath."""
    data = {"file": (BytesIO(content), filename)}
    if relpath is not None:
        data["relpath"] = relpath
    return client.post(
        "/api/genesis/files/upload", data=data, content_type="multipart/form-data"
    )


def test_upload_single_file(client, tmp_path):
    """A plain file (no relpath) lands directly in the uploads root."""
    resp = _post_upload(client, b"hello world", "notes.txt")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["filename"] == "notes.txt"
    dest = tmp_path / "uploads" / "notes.txt"
    assert dest.read_bytes() == b"hello world"


def test_upload_preserves_folder_structure(client, tmp_path):
    """A relpath recreates the folder tree under the uploads root."""
    resp = _post_upload(
        client, b"data", "notes.txt", relpath="FDE Project Challenge/data/notes.txt"
    )
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["filename"] == "FDE Project Challenge/data/notes.txt"
    dest = tmp_path / "uploads" / "FDE Project Challenge" / "data" / "notes.txt"
    assert dest.read_bytes() == b"data"


def test_upload_relpath_traversal_stays_contained(client, tmp_path):
    """Traversal segments (..) are dropped; the file cannot escape uploads."""
    resp = _post_upload(client, b"x", "evil.txt", relpath="../../etc/evil.txt")
    assert resp.status_code == 200
    body = resp.get_json()
    # ".." segments dropped → lands at uploads/etc/evil.txt, still contained.
    uploads = (tmp_path / "uploads").resolve()
    assert uploads in Path(body["path"]).resolve().parents
    assert (tmp_path / "uploads" / "etc" / "evil.txt").exists()
    # Nothing was written outside the uploads sandbox.
    assert not (tmp_path / "etc").exists()


def test_upload_absolute_relpath_reinterpreted_under_uploads(client, tmp_path):
    """An absolute-looking relpath is treated as relative to the uploads root.

    The leaf name is deliberately neutral. This case is about PATH
    REINTERPRETATION, and it previously used ``/etc/passwd`` — whose leaf the
    credential vocabulary now refuses on its own merits, so the assertion would
    have passed or failed for a reason that has nothing to do with the property
    under test. The credential-leaf behaviour is pinned separately below.
    """
    resp = _post_upload(client, b"x", "hosts", relpath="/etc/hosts")
    assert resp.status_code == 200
    assert (tmp_path / "uploads" / "etc" / "hosts").exists()


def test_upload_credential_named_leaf_is_refused_even_when_contained(client, tmp_path):
    """Containment is not the only reason an upload is refused.

    ``/etc/passwd`` reinterprets to a path safely inside the uploads root, so
    the containment rules have no objection to it. It is refused because the
    leaf NAMES a credential — which is what stops the file browser being used
    to plant one at a name the reader will later trust.
    """
    resp = _post_upload(client, b"x", "passwd", relpath="/etc/passwd")
    assert resp.status_code == 403
    assert not (tmp_path / "uploads" / "etc" / "passwd").exists()


def test_upload_deduplicates_within_folder(client, tmp_path):
    """Uploading the same relpath twice keeps both via -1 suffix."""
    _post_upload(client, b"first", "notes.txt", relpath="Proj/notes.txt")
    resp2 = _post_upload(client, b"second", "notes.txt", relpath="Proj/notes.txt")
    assert resp2.status_code == 200
    assert (tmp_path / "uploads" / "Proj" / "notes.txt").read_bytes() == b"first"
    assert (tmp_path / "uploads" / "Proj" / "notes-1.txt").read_bytes() == b"second"


def test_upload_blocked_leaf_name(client, tmp_path):
    """A blocked filename (secrets.env) as the leaf is rejected with 403."""
    resp = _post_upload(client, b"SECRET=1", "secrets.env", relpath="Proj/secrets.env")
    assert resp.status_code == 403


def test_upload_subdir_collides_with_existing_file(client, tmp_path):
    """A relpath subdir colliding with an existing file returns a clean 400, not 500."""
    # Pre-create a regular file where the folder upload wants a directory.
    uploads = tmp_path / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    (uploads / "data").write_text("i am a file, not a dir")

    resp = _post_upload(client, b"x", "x.txt", relpath="data/x.txt")
    assert resp.status_code == 400
    assert "save" in resp.get_json()["error"].lower()


def test_upload_blocked_subdir_creates_no_orphan_dir(client, tmp_path):
    """A relpath whose subdir is blocked is rejected WITHOUT creating the dir."""
    resp = _post_upload(client, b"x", "x.txt", relpath="topsecret/x.txt")
    assert resp.status_code == 403
    # The rejected upload must not have created the directory on disk.
    assert not (tmp_path / "uploads" / "topsecret").exists()


def test_upload_too_large(client, tmp_path):
    """A file exceeding the upload size limit returns 413."""

    original_limit = files_mod._MAX_UPLOAD_SIZE
    files_mod._MAX_UPLOAD_SIZE = 100
    try:
        resp = _post_upload(client, b"x" * 200, "big.txt")
        assert resp.status_code == 413
    finally:
        files_mod._MAX_UPLOAD_SIZE = original_limit


# ── SQLite artifacts must be unreachable through every file route ──────────
#
# Not a privacy rule. These routes run inside genesis-server, which holds POSIX
# locks on the live database, and POSIX releases ALL of a process's locks on a
# file when that process closes ANY descriptor to it. So a single READ through
# this API drops the server's lock and seeds the WAL split-brain that malformed
# a production database in under two minutes. The -shm is 32 KB, comfortably
# under _MAX_FILE_SIZE, so the size cap never stood in the way.


@pytest.mark.parametrize(
    "name",
    [
        "genesis.db",
        "genesis.db-wal",
        "genesis.db-shm",
        "genesis.db-journal",
        "queue.sqlite",
        "index.sqlite3",
        "GENESIS.DB",  # case-insensitive
        "other.sqlite-shm",
    ],
)
def test_sqlite_artifacts_are_refused_by_read(client, tmp_path, name):
    (tmp_path / name).write_bytes(b"SQLite format 3\x00")
    resp = client.get(f"/api/genesis/files/read?path={tmp_path / name}")
    assert resp.status_code == 403, f"{name} was readable — this opens it in-process"


def _db_file(tmp_path, name="genesis.db"):
    db = tmp_path / name
    db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 4096)
    return db


@pytest.mark.parametrize("route,method", [
    ("/api/genesis/files/read", "get"),
    ("/api/genesis/files/download", "get"),
    ("/api/genesis/files/delete", "delete"),
    ("/api/genesis/files/write", "put"),
])
def test_every_path_route_refuses_a_database(client, tmp_path, route, method):
    """Assert on the ROUTES, not just the helper — and cover the MUTATING ones.

    An earlier revision of this test covered only read/download/delete. An
    adversarial review then narrowed the block to
    ``... and request.method in ("GET", "DELETE")``, kept the whole file GREEN at
    34 passed, and truncated a database through ``PUT /files/write`` from 8192
    bytes to 5. A refusal test that omits the routes which WRITE is not testing
    the thing that loses data.
    """
    db = _db_file(tmp_path)
    before = db.stat().st_size

    if method == "put":
        resp = client.put(route, json={"path": str(db), "content": "x"})
    else:
        resp = getattr(client, method)(f"{route}?path={db}")

    assert resp.status_code == 403, f"{route} reached the database"
    assert db.exists(), f"{route} deleted the database despite refusing"
    # The size assertion is what makes the write case non-vacuous: a 403 alone
    # would not catch a route that refuses AFTER writing.
    assert db.stat().st_size == before, f"{route} MODIFIED the database"


def test_create_and_rename_refuse_database_destinations(client, tmp_path):
    """The two routes that CONSTRUCT a destination rather than receiving one."""
    resp = client.post(
        "/api/genesis/files/create",
        json={"path": str(tmp_path / "new.db"), "content": "x"},
    )
    assert resp.status_code == 403
    assert not (tmp_path / "new.db").exists()

    plain = tmp_path / "plain.txt"
    plain.write_text("x")
    resp = client.post(
        "/api/genesis/files/rename",
        json={"path": str(plain), "new_name": "new.db"},
    )
    assert resp.status_code == 403
    assert plain.exists(), "rename moved the file despite refusing"


def test_an_ordinary_held_file_is_still_readable(client, tmp_path):
    """Holding a descriptor is not by itself grounds to refuse.

    Review named the regression this prevents: normal bootstrap installs a
    RotatingFileHandler on ~/genesis/logs/genesis.log, so an identity check that
    matched ANY open inode made the current log return 403 on every route —
    read, download, write, delete and rename. Closing a descriptor is only
    dangerous when the process holds SQLite locks on that inode, so only
    database-shaped descriptors are candidates.
    """
    log = tmp_path / "genesis.log"
    log.write_text("a log line")

    fh = open(log, "a")  # noqa: SIM115 — the open handler IS the condition
    try:
        resp = client.get(f"/api/genesis/files/read?path={log}")
        assert resp.status_code == 200, "an open log file was refused"
        assert resp.get_json()["content"] == "a log line"
    finally:
        fh.close()


def test_a_directory_named_like_a_database_is_still_usable(client, tmp_path):
    """A directory cannot be opened as a database, so the name rule must not claim it."""
    for name in ("project.db", "fixtures.sqlite"):
        d = tmp_path / name
        d.mkdir()
        (d / "note.txt").write_text("x")
        resp = client.get(f"/api/genesis/files?path={d}")
        assert resp.status_code == 200, f"directory {name} was refused"


def test_an_unreadable_subtree_refuses_the_rename(client, tmp_path):
    """Fail CLOSED when the tree cannot be fully inspected.

    Path.rglob silently omits directories it cannot descend into, so the guard
    could return False having never seen part of the tree while claiming to fail
    closed. Review named the case: a live database under a subdirectory that
    later loses search permission.
    """
    tree = tmp_path / "tree"
    private = tree / "private"
    private.mkdir(parents=True)
    (private / "live.db").write_bytes(b"SQLite format 3\x00")
    private.chmod(0o000)
    try:
        resp = client.post(
            "/api/genesis/files/rename",
            json={"path": str(tree), "new_name": "tree-old"},
        )
        if os.geteuid() == 0:
            pytest.skip("running as root — permission bits do not restrict the walk")
        assert resp.status_code == 403, "an uninspectable subtree was waved through"
        assert tree.exists()
    finally:
        private.chmod(0o755)


def test_renaming_a_directory_containing_a_database_is_refused(client, tmp_path):
    """Moving the parent relocates the database without ever opening it.

    Outside the literal "never open a database" rule, same data loss: the server
    keeps writing through descriptors whose directory entry moved, and the next
    connection creates a fresh empty database at the original path. MEASURED
    reachable (200) before the guard.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _db_file(data_dir)

    resp = client.post(
        "/api/genesis/files/rename",
        json={"path": str(data_dir), "new_name": "data-old"},
    )
    assert resp.status_code == 403
    assert data_dir.exists(), "the data directory was moved"
    assert not (tmp_path / "data-old").exists()


def test_renaming_an_ordinary_directory_still_works(client, tmp_path):
    """Control for the guard above — it must not freeze the file browser."""
    plain_dir = tmp_path / "notes"
    plain_dir.mkdir()
    (plain_dir / "a.md").write_text("x")

    resp = client.post(
        "/api/genesis/files/rename",
        json={"path": str(plain_dir), "new_name": "notes-old"},
    )
    assert resp.status_code == 200
    assert (tmp_path / "notes-old").is_dir()


def test_symlink_to_a_database_is_refused(client, tmp_path):
    """The check runs on the RESOLVED name, so an innocent-looking link fails."""
    real = tmp_path / "genesis.db"
    real.write_bytes(b"SQLite format 3\x00")
    link = tmp_path / "notes.txt"
    link.symlink_to(real)

    resp = client.get(f"/api/genesis/files/read?path={link}")
    assert resp.status_code == 403


def test_ordinary_files_beside_a_database_still_work(client, tmp_path):
    """Control: the rule must block the database CLASS, not the directory.

    Without this, a rule that refused everything would pass every assertion
    above while breaking the file browser entirely.
    """
    (tmp_path / "genesis.db").write_bytes(b"SQLite format 3\x00")
    notes = tmp_path / "notes.md"
    notes.write_text("still readable")

    resp = client.get(f"/api/genesis/files/read?path={notes}")
    assert resp.status_code == 200
    assert resp.get_json()["content"] == "still readable"


@pytest.mark.parametrize("name", ["report.db.txt", "database.md", "sqlite-notes.txt"])
def test_lookalike_names_are_not_over_blocked(client, tmp_path, name):
    """Names that merely mention a database are ordinary files."""
    (tmp_path / name).write_text("ok")
    resp = client.get(f"/api/genesis/files/read?path={tmp_path / name}")
    assert resp.status_code == 200


# ── The configured database area ──────────────────────────────────────────
#
# The one AUTHORITATIVE rule: the path comes from config rather than from a
# guess about names, so it covers the database under ANY spelling — including
# the extensionless form genesis.env supports — and every sidecar beside it.


@pytest.fixture()
def db_area(tmp_path, monkeypatch):
    """Point the configured database INSIDE the allowed root, and return it."""
    area = tmp_path / "data"
    area.mkdir()
    db = area / "configured-db-no-extension"  # deliberately unrecognisable by name
    db.write_bytes(b"SQLite format 3\x00")
    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: db)
    return db


@pytest.mark.parametrize("route,method", [
    ("/api/genesis/files/read", "get"),
    ("/api/genesis/files/download", "get"),
    ("/api/genesis/files/delete", "delete"),
    ("/api/genesis/files/write", "put"),
])
def test_the_configured_database_is_refused_under_any_name(client, db_area, route, method):
    """Named so the suffix rule cannot possibly match — config is what catches it."""
    assert not files_mod._is_sqlite_artifact(db_area.name), "fixture no longer isolates config"
    before = db_area.stat().st_size

    if method == "put":
        resp = client.put(route, json={"path": str(db_area), "content": "x"})
    else:
        resp = getattr(client, method)(f"{route}?path={db_area}")

    assert resp.status_code == 403, f"{route} reached the configured database"
    assert db_area.exists() and db_area.stat().st_size == before


@pytest.mark.parametrize("sidecar", ["-wal", "-shm", "-journal", "-mj7b3a91e0"])
def test_sidecars_of_the_configured_database_are_refused(client, db_area, sidecar):
    """Sidecars inherit the base name, so a suffix rule cannot see them either.

    This is the case review raised twice: a WAL sidecar does not begin with the
    SQLite magic and its base name carries no recognised suffix. Being BESIDE
    the configured database is what catches it.
    """
    side = db_area.parent / (db_area.name + sidecar)
    side.write_bytes(b"\x37\x7f\x06\x82" + b"\x00" * 64)  # a WAL header, not magic

    resp = client.get(f"/api/genesis/files/read?path={side}")
    assert resp.status_code == 403, f"{sidecar} was reachable"


def test_renaming_the_database_directory_is_refused(client, db_area):
    """Moving the parent relocates the database without ever opening it."""
    resp = client.post(
        "/api/genesis/files/rename",
        json={"path": str(db_area.parent), "new_name": "data-old"},
    )
    assert resp.status_code == 403
    assert db_area.parent.exists()


def test_files_outside_the_database_area_are_unaffected(client, db_area, tmp_path):
    """Control: the rule is scoped to that directory, not to the whole root."""
    notes = tmp_path / "notes.md"
    notes.write_text("still readable")

    resp = client.get(f"/api/genesis/files/read?path={notes}")
    assert resp.status_code == 200
    assert resp.get_json()["content"] == "still readable"


# ---------------------------------------------------------------------------
# Round 6. Each test below pins something that MUTATION proved was not pinned:
# the two rules were asserted in prose and in review, and the suite stayed green
# with them removed. A guarantee nothing can turn red is a comment.
# ---------------------------------------------------------------------------


def _db_area(tmp_path, monkeypatch, *, db_name="genesis.db", depth=("db_area",)):
    """Point the configured database INSIDE the allowed root, at *depth*."""
    area = tmp_path
    for part in depth:
        area = area / part
    area.mkdir(parents=True, exist_ok=True)
    db = area / db_name
    db.write_bytes(b"SQLite format 3\x00")
    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: db)
    return db


def test_the_configured_data_directory_is_still_browsable(client, tmp_path, monkeypatch):
    """THE REGRESSION Devin caught: listing a directory opens nothing.

    The data directory is itself "inside the configured database area", so the
    area rule refused it and `file_list` returned 403 — taking every ordinary
    file in it with it. The database must stay unreadable; the directory must
    stay listable. Those are different questions and the guard was answering
    only one.
    """
    db = _db_area(tmp_path, monkeypatch)
    (db.parent / "notes.txt").write_text("ordinary file living beside a database")

    listing = client.get(f"/api/genesis/files?path={db.parent}")
    assert listing.status_code == 200, (
        "the configured data directory must be browsable — listing it opens no file"
    )
    names = [e["name"] for e in listing.get_json()["entries"]]
    assert "notes.txt" in names

    # ...and the database inside it is STILL refused. Both, or neither matters.
    assert client.get(f"/api/genesis/files/read?path={db}").status_code == 403
    assert client.get(f"/api/genesis/files/read?path={db}-wal").status_code == 403
    assert client.delete(f"/api/genesis/files/delete?path={db}").status_code == 403


def test_a_database_directly_in_an_allowed_root_does_not_deny_the_root(
    client, tmp_path, monkeypatch
):
    """A supported config shape that naive directory-scoping turns into a wall.

    With `~/genesis/genesis.db` the database's parent IS an allowed root, so
    "everything beside it" is everything — the browser would refuse the entire
    tree, uploads included. Fails safe, which is exactly why it could ship
    unnoticed while making the feature useless.
    """
    db = _db_area(tmp_path, monkeypatch, depth=())  # db sits in the root itself
    sibling = tmp_path / "unrelated.txt"
    sibling.write_text("nothing to do with any database")

    assert client.get(f"/api/genesis/files/read?path={sibling}").status_code == 200, (
        "an unrelated file in the allowed root was refused because the database "
        "happens to live in that root — the whole root is denied"
    )
    # The database and its sidecars are still covered, by their own name.
    assert client.get(f"/api/genesis/files/read?path={db}").status_code == 403
    (tmp_path / "genesis.db-wal").write_bytes(b"\x00")
    assert client.get(f"/api/genesis/files/read?path={tmp_path / 'genesis.db-wal'}").status_code == 403


def test_a_relative_configured_path_still_protects_the_database(
    client, tmp_path, monkeypatch
):
    """A RELATIVE configured path must resolve, not be refused.

    THIS TEST EXISTS BECAUSE I GOT IT BACKWARDS. An earlier round-6 revision
    refused relative paths on the reasoning that resolving one against the
    process CWD is "meaningless". Review executed it: `genesis_db_path()`
    returns the configured value unresolved, and the server opens the database
    by resolving that same value from that same CWD — and this guard runs IN
    that process. So refusing identity did not make the guard stricter, it
    switched the authoritative half OFF: the name rule missed a database called
    `store` and `_is_allowed` returned True FOR THE LIVE DATABASE. A 403 became
    a fail-open, in the round-6 fix, on the one file this module protects.

    The assertion is therefore the opposite of what it was: a relative path
    resolves to the same file and that file stays refused.
    """
    area = tmp_path / "data"
    area.mkdir()
    db = area / "store"  # extensionless: the NAME RULE CANNOT SEE THIS
    db.write_bytes(b"SQLite format 3\x00")
    assert not files_mod._is_sqlite_artifact(db.name), (
        "fixture must use a name the suffix rule cannot match, or this test "
        "passes on the name rule and proves nothing about identity"
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: Path("data/store"))

    assert client.get(f"/api/genesis/files/read?path={db}").status_code == 403, (
        "a relative configured path left the live database READABLE through "
        "the file routes"
    )
    resolved_db, _area = files_mod._configured_db_identity()
    assert resolved_db == db.resolve()


def test_a_sibling_sharing_the_database_name_prefix_is_not_blocked(
    client, tmp_path, monkeypatch
):
    """The prefix match must be ANCHORED on the separator.

    With the database directly in an allowed root, sidecars are covered by name
    prefix. A bare `startswith` matches every CONTINUATION: review executed it
    with a database named `x` and found `xyz.txt`, `xtra-notes.md` and
    `xylophone.py` all refused — the same over-blocking the directory exemption
    exists to undo, reintroduced three lines below it and spread across an
    entire allowed root.
    """
    _db_area(tmp_path, monkeypatch, db_name="x", depth=())
    innocent = tmp_path / "xyz.txt"
    innocent.write_text("shares a prefix with the database name, is not a sidecar")

    assert client.get(f"/api/genesis/files/read?path={innocent}").status_code == 200, (
        "an unrelated file was blocked for sharing the database's name prefix"
    )
    # ...while the real sidecars, which are separator-anchored, stay refused.
    for sidecar in ("x-wal", "x-shm", "x-journal", "x.pre-restore.1789"):
        (tmp_path / sidecar).write_bytes(b"\x00")
        assert (
            client.get(f"/api/genesis/files/read?path={tmp_path / sidecar}").status_code
            == 403
        ), f"anchoring lost a real sidecar: {sidecar}"


def test_unreadable_config_does_not_turn_every_route_into_a_500(
    client, tmp_path, monkeypatch
):
    """`_configured_db_identity` documents "(None, None) on failure" — it must
    hold for a raising `resolve()`, not just a raising import.

    An earlier round-6 revision left `resolve()` OUTSIDE the try, so an OSError
    (symlink loop, unreadable component) escaped `_is_allowed` and every route
    returned 500 instead of falling back to the name rule.
    """

    class _Exploding(Path):
        def resolve(self, strict=False):  # noqa: ARG002
            raise OSError("simulated symlink loop")

    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: _Exploding(tmp_path / "x"))
    ordinary = tmp_path / "plain.txt"
    ordinary.write_text("readable")

    assert files_mod._configured_db_identity() == (None, None)
    assert client.get(f"/api/genesis/files/read?path={ordinary}").status_code == 200


def test_renaming_a_grandparent_of_the_configured_database_is_refused(
    client, tmp_path, monkeypatch
):
    """The rename walk's CONFIG branch — mutation showed it was never reached.

    `test_renaming_the_database_directory_is_refused` gets its 403 from
    `_is_allowed` before `file_rename` ever runs the walk, so replacing the
    walk's config branch with the name check alone left the suite green. Nesting
    the database one level deeper and renaming the GRANDparent is what actually
    exercises it: the grandparent is an ordinary directory by name, and only the
    walk can know what it contains.
    """
    db = _db_area(tmp_path, monkeypatch, db_name="store", depth=("outer", "inner"))
    assert not files_mod._is_sqlite_artifact(db.name), (
        "fixture must use a name the suffix rule CANNOT match, or the walk's "
        "config branch is not what refuses the rename"
    )
    grandparent = db.parent.parent

    resp = client.post(
        "/api/genesis/files/rename",
        json={"path": str(grandparent), "new_name": "moved"},
    )

    assert resp.status_code == 403, (
        "renaming a directory that CONTAINS the configured database was allowed "
        "— the walk's configured-area branch did not fire"
    )
    assert grandparent.exists() and not (tmp_path / "moved").exists()


def test_containment_is_checked_before_any_filesystem_call(tmp_path, monkeypatch):
    """The CodeQL fix, re-pinned — over BOTH filesystem surfaces.

    Two prior versions of this test were vacuous, in different ways, and the
    second one is why this docstring is long.

    The original patched `_locked_by_this_process`, which the cut-back deleted,
    so the test went with it and was never re-pointed. My replacement patched
    `Path.is_dir` — and review EXECUTED the exact mutation the docstring named
    (a `_contains_live_database` call above the containment check) and watched
    the full recursive walk of an out-of-root path run to completion with
    `touched == []`. The walk uses `os.scandir` and `os.DirEntry.is_dir`, which
    a `Path.is_dir` patch cannot see. So it pinned `resolved.is_dir()` and
    nothing else, while claiming to pin the ordering.

    The lesson generalises past this file: patching a method on `Path` does not
    observe the `os` module's own directory API, and the walk that matters here
    uses the latter. Watch both, or watch nothing.
    """
    import os as _os

    touched: list[str] = []
    real_is_dir = Path.is_dir
    real_scandir = _os.scandir

    def _recording_is_dir(self, *a, **kw):
        touched.append(str(self))
        return real_is_dir(self, *a, **kw)

    def _recording_scandir(path=".", *a, **kw):
        touched.append(str(path))
        return real_scandir(path, *a, **kw)

    monkeypatch.setattr(Path, "is_dir", _recording_is_dir)
    monkeypatch.setattr(_os, "scandir", _recording_scandir)
    # monkeypatch, NOT bare assignment: an earlier version left the module
    # global pointing at a torn-down tmp_path for every later test in the
    # process. Nothing depended on it, which is exactly how that survives.
    monkeypatch.setattr(files_mod, "_ALLOWED_ROOTS", [tmp_path])

    outside = tmp_path.parent / "outside-every-root"
    outside.mkdir(exist_ok=True)
    (outside / "decoy.txt").write_text("must never be walked")

    assert files_mod._is_allowed(outside) is False

    assert not any("outside-every-root" in t for t in touched), (
        "an out-of-root path reached a filesystem call — containment is no "
        f"longer checked first, which is the py/path-injection shape. Touched: {touched}"
    )


def test_a_database_ABOVE_the_allowed_roots_does_not_deny_them_all(
    client, tmp_path, monkeypatch
):
    """The CLASS, not the case.

    Fixing "the database's parent IS an allowed root" left its sibling alive:
    a parent that is an ANCESTOR of the roots. With `~/genesis.db` the area
    becomes `~`, and `~/genesis`, `~/.genesis` and `~/.claude` are all beneath
    it — so every file in all three roots is refused at once. Review (Devin)
    found it immediately after the first fix landed, which is the signal that
    the first fix answered an instance.

    Directory-scoping now applies only where the parent lies STRICTLY INSIDE a
    root, which covers both arrangements and any third one of the same shape.
    """
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setattr(files_mod, "_ALLOWED_ROOTS", [root])
    db = tmp_path / "genesis.db"  # ABOVE the root, not in it
    db.write_bytes(b"SQLite format 3\x00")
    monkeypatch.setattr("genesis.env.genesis_db_path", lambda: db)

    ordinary = root / "README.md"
    ordinary.write_text("an ordinary file in an allowed root")

    _db, area = files_mod._configured_db_identity()
    assert area is None, (
        f"area={area} is an ancestor of the allowed root — every file beneath "
        "it is refused, which is the whole root"
    )
    assert client.get(f"/api/genesis/files/read?path={ordinary}").status_code == 200, (
        "a database ABOVE the allowed roots denied every file inside them"
    )


def test_the_rename_scan_bound_stops_before_materialising_the_directory(
    tmp_path, monkeypatch
):
    """A bound checked after the allocation is not a bound.

    `list(it)` materialised every entry before the counter could refuse, so a
    hostile directory paid full enumeration and allocation cost first. Asserted
    by counting what the walk actually PULLS from the iterator: it must stop
    just past the limit, not consume the whole directory.
    """
    monkeypatch.setattr(files_mod, "_RENAME_SCAN_MAX_ENTRIES", 5)
    big = tmp_path / "big"
    big.mkdir()
    for i in range(40):
        (big / f"f{i:03d}.txt").write_text("x")

    pulled = 0
    real_scandir = files_mod.os.scandir

    class _CountingScandir:
        def __init__(self, path):
            self._it = real_scandir(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._it.__exit__(*exc)

        def __iter__(self):
            return self

        def __next__(self):
            nonlocal pulled
            entry = next(self._it)
            pulled += 1
            return entry

    monkeypatch.setattr(files_mod.os, "scandir", lambda p: _CountingScandir(p))

    assert files_mod._directory_rename_refusal(big)  # refused on the bound
    assert pulled <= 10, (
        f"the walk pulled {pulled} of 40 entries against a bound of 5 — it is "
        "materialising the directory before the bound can stop it"
    )
