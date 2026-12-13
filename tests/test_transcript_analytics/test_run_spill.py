"""Run-scoped spill folders: what a sweep may remove, and what it never touches."""

import fcntl
import gc
import os
import time
from pathlib import Path

import pytest

from genesis.transcript_analytics import query, spill

_OLD = 3 * 3600


@pytest.fixture
def override(tmp_path, monkeypatch):
    root = tmp_path / "spill"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("TA_DUCKDB_TMP", str(root))
    monkeypatch.delenv("GENESIS_TRANSCRIPT_SPILL_DIR", raising=False)
    monkeypatch.setattr(spill, "_SWEEP_PAUSE_S", 0)
    return root


@pytest.fixture
def default_root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("TA_DUCKDB_TMP", raising=False)
    monkeypatch.delenv("GENESIS_TRANSCRIPT_SPILL_DIR", raising=False)
    monkeypatch.setattr(spill, "_SWEEP_PAUSE_S", 0)
    root = spill.root()
    assert root == tmp_path / "tmp/transcript-analytics/duckdb"
    return root


def _age(path, seconds):
    then = time.time() - seconds
    os.utime(path, (then, then), follow_symlinks=False)


def _free_run(token):
    """A run folder whose launcher and scope are gone: its lock is free."""
    folder, fd = spill.new_run(spill.namespace(spill.root()), token)
    os.close(fd)
    return folder


def _snapshot(root):
    out = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_symlink():
            out[rel] = ("link", os.readlink(path))
        elif path.is_dir():
            out[rel] = ("dir", None)
        else:
            out[rel] = ("file", path.read_bytes())
    return out


def _cycle(tmp_path):
    data = tmp_path / "data"
    data.mkdir(mode=0o700, exist_ok=True)
    con = query.connect(data, memory_limit="16MB", threads=1, live=True)
    con.close()
    con = None
    gc.collect()


def test_a_connection_holding_its_run_is_not_swept(override):
    """PR2-2 (c): flock conflicts between separate open descriptions, so a sweep
    in the same process cannot take a lock that process's open connection holds."""
    temporary = query._spill_directory()
    try:
        (folder,) = (override / "ta-runs").glob("run-*")
        assert spill.sweep() == 0
        assert Path(temporary.name).parent == folder
    finally:
        temporary.cleanup()
    assert list((override / "ta-runs").iterdir()) == []


def test_a_shared_override_root_with_foreign_entries_is_untouched(tmp_path, override):
    """PR2-3: nothing outside ta-runs is inspected, whatever it holds or how old."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("outside")
    (override / "private-other").mkdir()
    (override / "private-other/notes.txt").write_text("another program's notes")
    (override / "private-lockable").mkdir()
    (override / "private-lockable/.owner.lock").write_bytes(b"")
    (override / "private-lockable/notes.txt").write_text("not spill")
    (override / "private-spill").mkdir()
    (override / "private-spill/duckdb_temp_storage_X-0.tmp").write_bytes(b"spill")
    (override / "private-file").write_text("a file")
    (override / "private-link").symlink_to(outside, target_is_directory=True)
    (override / "run-x").mkdir()
    (override / "run-x/.lock").write_bytes(b"")
    for entry in override.iterdir():
        _age(entry, _OLD)
    before = _snapshot(override)
    assert spill.sweep() == 0
    _cycle(tmp_path)
    after = _snapshot(override)
    assert after.pop("ta-runs") == ("dir", None)
    assert after == before
    assert (outside / "keep.txt").read_text() == "outside"


def test_the_legacy_pass_removes_only_old_real_folders_at_the_default_root(tmp_path, default_root):
    """PR2-4: folders older versions left are removed once they are 2 hours old."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("outside")
    old, young = default_root / "private-a", default_root / "private-b"
    for folder in (old, young):
        folder.mkdir(mode=0o700)
        (folder / "duckdb_temp_storage_S32K-0.tmp").write_bytes(b"x")
    (default_root / "private-file").write_text("a file")
    (default_root / "private-link").symlink_to(outside, target_is_directory=True)
    for entry in (old, default_root / "private-file", default_root / "private-link"):
        _age(entry, _OLD)
    _age(young, 3600)
    assert spill.sweep() == 1
    assert not old.exists()
    assert young.exists()
    assert (default_root / "private-file").read_text() == "a file"
    assert (default_root / "private-link").is_symlink()
    assert (outside / "keep.txt").read_text() == "outside"


def test_the_legacy_pass_shares_the_sweep_budget(default_root):
    """PR2-4: 25 removals per sweep in all; free runs come first."""
    for i in range(30):
        folder = default_root / f"private-{i:02d}"
        folder.mkdir(mode=0o700)
        _age(folder, _OLD)
    assert spill.sweep() == spill._SWEEP_MAX == 25
    assert len(list(default_root.glob("private-*"))) == 5
    for i in range(3):
        _free_run(f"{i:032x}")
    assert spill.sweep() == 3 + 5
    assert list(default_root.glob("private-*")) == []
    assert list((default_root / "ta-runs").iterdir()) == []


def test_free_runs_come_before_the_legacy_budget(default_root):
    for i in range(30):
        folder = default_root / f"private-{i:02d}"
        folder.mkdir(mode=0o700)
        _age(folder, _OLD)
    for i in range(3):
        _free_run(f"{i:032x}")
    assert spill.sweep() == 25
    assert list((default_root / "ta-runs").iterdir()) == []
    assert len(list(default_root.glob("private-*"))) == 30 - 22


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes a 0500 folder's entries")
def test_a_run_that_survives_removal_is_not_counted(override):
    """PR2-5: rmtree without ignore_errors; a failure is skipped, not counted."""
    stuck = _free_run("a" * 32)
    later = _free_run("b" * 32)
    stuck.chmod(0o500)
    try:
        assert spill.sweep() == 1
        assert stuck.exists()
        assert not later.exists()
    finally:
        stuck.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root removes a 0500 folder's entries")
def test_an_interrupted_removal_keeps_the_lock_for_the_next_sweep(override):
    """The lock file goes last: a removal that fails partway leaves a folder a
    later sweep can still take, never one without its lock."""
    folder = _free_run("f" * 32)
    stuck = folder / "private-stuck"
    stuck.mkdir(mode=0o700)
    (stuck / "duckdb_temp_storage_S32K-0.tmp").write_bytes(b"x")
    (folder / "private-ok").mkdir(mode=0o700)
    stuck.chmod(0o500)
    try:
        assert spill.sweep() == 0
        assert (folder / spill._LOCK).exists()
    finally:
        stuck.chmod(0o700)
    assert spill.sweep() == 1
    assert not folder.exists()


def test_the_lock_file_is_removed_after_everything_else(override, monkeypatch):
    folder = _free_run("9" * 32)
    for i in range(6):
        (folder / f"private-{i}").mkdir(mode=0o700)
        (folder / f"private-{i}" / "duckdb_temp_storage_S32K-0.tmp").write_bytes(b"x")
        (folder / f"stray-{i}.tmp").write_bytes(b"x")
    removed, real_unlink = [], os.unlink

    def unlink(path, *a, **kw):
        removed.append(os.path.basename(path))
        return real_unlink(path, *a, **kw)

    monkeypatch.setattr(spill.os, "unlink", unlink)
    assert spill.remove_run(folder)
    assert not folder.exists()
    assert removed[-1] == spill._LOCK
    assert removed.count(spill._LOCK) == 1


def test_a_run_name_is_only_ever_visible_locked(override):
    """PR2-6: staging folders are never swept, and new_run returns a held lock."""
    staging = spill.namespace(override) / f".new-{'c' * 32}"
    staging.mkdir(mode=0o700)
    (staging / ".lock").write_bytes(b"")
    folder, fd = spill.new_run(spill.namespace(override), "d" * 32)
    try:
        assert folder.name == f"run-{'d' * 32}"
        probe = os.open(folder / ".lock", os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
        assert spill.sweep() == 0
        assert staging.exists()
        assert folder.exists()
    finally:
        os.close(fd)


@pytest.mark.parametrize("kind", ["link", "group-open", "outside", "relative", "missing"])
def test_the_child_refuses_a_bad_handed_folder(tmp_path, override, monkeypatch, kind):
    """PR2-7: a handed folder is validated, never created, and fails closed."""
    runs = spill.namespace(override)
    if kind == "link":
        target = tmp_path / "elsewhere"
        target.mkdir(mode=0o700)
        handed = runs / "run-link"
        handed.symlink_to(target, target_is_directory=True)
    elif kind == "group-open":
        handed = runs / "run-open"
        handed.mkdir()
        handed.chmod(0o770)
    elif kind == "outside":
        handed = override / "run-x"
        handed.mkdir(mode=0o700)
    elif kind == "relative":
        handed = Path("ta-runs/run-rel")
    else:
        handed = runs / "run-missing"
    monkeypatch.setenv(spill.SPILL_ENV, str(handed))
    before = _snapshot(override)
    with pytest.raises(ValueError):
        query._spill_directory()
    assert _snapshot(override) == before
    assert not list(tmp_path.rglob("private-*"))


def test_a_folder_owned_by_someone_else_is_refused(override, monkeypatch):
    """PR2-7: ownership is part of the handed-folder check."""
    handed = spill.namespace(override) / "run-foreign"
    handed.mkdir(mode=0o700)
    real, calls = os.getuid(), []

    def getuid():
        # The namespace is checked first and stays ours; the run folder is not.
        calls.append(None)
        return real if len(calls) == 1 else real + 1

    monkeypatch.setattr(spill.os, "getuid", getuid)
    with pytest.raises(ValueError):
        spill.handed_run(override, str(handed))
    assert len(calls) == 2


def test_a_failed_private_check_releases_the_own_run(override, monkeypatch):
    """The lock fd is released even when validating the new private directory
    raises, because TemporaryDirectory's finalizer skips the cleanup override."""
    real_lstat = Path.lstat

    def lstat(self, *a, **kw):
        if self.name.startswith("private-"):
            raise PermissionError("simulated")
        return real_lstat(self, *a, **kw)

    before = len(os.listdir("/proc/self/fd"))
    with monkeypatch.context() as m, pytest.raises(PermissionError):
        m.setattr(Path, "lstat", lstat)
        query._spill_directory()
    assert len(os.listdir("/proc/self/fd")) == before
    assert list((override / "ta-runs").iterdir()) == []


def test_a_connection_never_sweeps(tmp_path, override):
    """PR2-8: interactive queries do not pay for a backlog; only ingest sweeps."""
    free = _free_run("e" * 32)
    _cycle(tmp_path)
    assert free.exists()
    assert [p.name for p in (override / "ta-runs").iterdir()] == [free.name]
