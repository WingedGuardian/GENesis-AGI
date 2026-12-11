"""Actual DuckDB spill storage stays private under permissive caller settings."""

import gc
import os
import stat
from pathlib import Path

import pytest

from genesis.transcript_analytics import query


@pytest.mark.parametrize("override", [False, True])
@pytest.mark.parametrize("preexisting", [False, True])
def test_spill_uses_private_connection_children(tmp_path, monkeypatch, override, preexisting):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ("custom" if override else "tmp/transcript-analytics/duckdb")
    if override:
        monkeypatch.setenv("TA_DUCKDB_TMP", str(root))
    else:
        monkeypatch.delenv("TA_DUCKDB_TMP", raising=False)
    if preexisting:
        root.mkdir(parents=True, mode=0o755)
        root.chmod(0o755)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    old = os.umask(0o022)
    first = second = None
    try:
        # live=True: this measures spill privacy, and 16 MB cannot compute every
        # derived view eagerly, which live=False does when no snapshot exists.
        first = query.connect(data, memory_limit="16MB", threads=1, live=True)
        second = query.connect(data, memory_limit="16MB", threads=1, live=True)
        children = sorted(root.glob("private-*"))
        assert len(children) == 2
        for child in children:
            assert stat.S_IMODE(child.stat().st_mode) == 0o700
            assert child.stat().st_uid == os.getuid()
        first.execute("CREATE TEMP TABLE spill AS SELECT i, md5(i::VARCHAR) s FROM range(400000) t(i)")
        spilled = [
            p
            for child in children
            for p in child.rglob("*")
            if p.is_file() and p.name != query._OWNER
        ]
        assert spilled, "the privacy test must actually spill"
        assert all(p.parent in children for p in spilled)
        assert second.execute("SELECT count(*) FROM turns").fetchone() == (0,)
    finally:
        if first is not None:
            first.close()
        if second is not None:
            second.close()
        first = second = None
        gc.collect()
        os.umask(old)
    assert not list(root.glob("private-*"))
    if preexisting:
        assert stat.S_IMODE(root.stat().st_mode) == 0o755


@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_unsafe_spill_roots_refuse_before_connection(tmp_path, monkeypatch, kind):
    root = tmp_path / "root"
    if kind == "symlink":
        target = tmp_path / "target"
        target.mkdir()
        root.symlink_to(target, target_is_directory=True)
    elif kind == "file":
        root.write_text("keep")
    else:
        root.mkdir()
        root.chmod(0o777)
    monkeypatch.setenv("TA_DUCKDB_TMP", str(root))
    with pytest.raises((ValueError, OSError)):
        query.connect(tmp_path / "data")
    assert not list(tmp_path.rglob("private-*"))


def test_sticky_shared_spill_root_uses_private_child(tmp_path, monkeypatch):
    root = tmp_path / "shared"
    root.mkdir()
    root.chmod(0o1777)
    monkeypatch.setenv("TA_DUCKDB_TMP", str(root))
    temporary = query._spill_directory()
    try:
        assert stat.S_IMODE(Path(temporary.name).stat().st_mode) == 0o700
        assert stat.S_IMODE(root.stat().st_mode) == 0o1777
    finally:
        temporary.cleanup()


def test_shared_location_keeps_its_permissions(tmp_path, monkeypatch):
    parent = tmp_path / "shared"
    parent.mkdir()
    parent.chmod(0o777)
    root = parent / "owned"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("TA_DUCKDB_TMP", str(root))
    temporary = query._spill_directory()
    try:
        assert stat.S_IMODE(Path(temporary.name).stat().st_mode) == 0o700
        assert stat.S_IMODE(parent.stat().st_mode) == 0o777
    finally:
        temporary.cleanup()


def _spill_root(tmp_path, monkeypatch):
    root = tmp_path / "spill"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("TA_DUCKDB_TMP", str(root))
    monkeypatch.setattr(query, "_SWEEP_PAUSE_S", 0)
    return root


def test_a_killed_runs_folder_is_swept_and_a_live_one_kept(tmp_path, monkeypatch):
    """A run killed outright never reaches the cleanup; its folder's lock dies
    with it, so the next connection removes the folder. A live one is kept."""
    import subprocess
    import sys

    root = _spill_root(tmp_path, monkeypatch)
    monkeypatch.setattr(query, "_FRESH_S", 0)
    code = (
        "import os, signal\n"
        "from genesis.transcript_analytics import query\n"
        "t = query._spill_directory()\n"
        "open(os.path.join(t.name, 'spill.bin'), 'wb').write(b'x' * 4096)\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    subprocess.run([sys.executable, "-c", code], env={**os.environ}, check=False)
    orphans = list(root.glob("private-*"))
    assert len(orphans) == 1 and (orphans[0] / "spill.bin").exists()

    live = query._spill_directory()
    assert query.sweep_orphaned_spill() == 1  # the orphan goes, the live one stays
    assert [p.name for p in root.glob("private-*")] == [Path(live.name).name]
    assert (Path(live.name) / query._OWNER).exists()
    other = query._spill_directory()
    assert query.sweep_orphaned_spill() == 0  # a sweep never takes a live folder
    assert {p.name for p in root.glob("private-*")} == {
        Path(live.name).name,
        Path(other.name).name,
    }
    live.cleanup()
    other.cleanup()


def test_a_connection_never_sweeps(tmp_path, monkeypatch):
    """Interactive queries do not pay for a backlog; the ingest job sweeps."""
    import time

    root = _spill_root(tmp_path, monkeypatch)
    old = root / "private-old"
    old.mkdir(mode=0o700)
    stale = time.time() - query._UNLOCKED_MIN_AGE_S - 60
    os.utime(old, (stale, stale))
    live = query._spill_directory()
    assert old.exists()
    live.cleanup()


def test_an_unlocked_folder_is_swept_only_when_older_than_any_run(tmp_path, monkeypatch):
    """Folders from before the lock existed carry no owner file; one younger
    than a run's lifetime could still be in use."""
    import time

    root = _spill_root(tmp_path, monkeypatch)
    young, old, foreign = root / "private-young", root / "private-old", root / "private-other"
    for folder in (young, old, foreign):
        folder.mkdir(mode=0o700)
        (folder / "duckdb_temp_storage_S32K-0.tmp").write_bytes(b"x")
    (foreign / "notes.txt").write_text("another program's file")
    stale = time.time() - query._UNLOCKED_MIN_AGE_S - 60
    for folder in (old, foreign):
        os.utime(folder, (stale, stale))
    assert query._sweep_orphaned(root) == 1
    # Too young, or not only DuckDB spill (a shared scratch root): kept.
    assert young.exists() and foreign.exists() and not old.exists()


def test_a_sweep_is_bounded(tmp_path, monkeypatch):
    import time

    root = _spill_root(tmp_path, monkeypatch)
    monkeypatch.setattr(query, "_SWEEP_MAX", 3)
    stale = time.time() - query._UNLOCKED_MIN_AGE_S - 60
    for i in range(5):
        folder = root / f"private-{i}"
        folder.mkdir(mode=0o700)
        os.utime(folder, (stale, stale))
    assert query._sweep_orphaned(root) == 3
    assert len(list(root.glob("private-*"))) == 2


def test_a_lockable_folder_changed_this_minute_is_left(tmp_path, monkeypatch):
    """A new connection creates its lock file, then locks it; a sweep in between
    finds the lock free, so a fresh folder waits for the next run."""
    root = _spill_root(tmp_path, monkeypatch)
    fresh = root / "private-fresh"
    fresh.mkdir(mode=0o700)
    (fresh / query._OWNER).write_bytes(b"")
    assert query._sweep_orphaned(root) == 0
    assert fresh.exists()

