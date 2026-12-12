"""Tests for the knowledge ingestion manifest (source→units provenance).

Focus: `remove_unit` — the unit-granular tombstone that keeps the manifest's
source-identity gate (`has_source`) honest when knowledge units are deleted.
"""

import errno
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from genesis.knowledge import file_sources, tree_index
from genesis.knowledge.file_sources import FileSourceError, check_file_origin
from genesis.knowledge.manifest import ManifestManager


def _mgr(tmp_path: Path) -> ManifestManager:
    return ManifestManager(root=tmp_path / "knowledge")


def test_original_copy_skips_an_unavailable_canonical_leaf(tmp_path, monkeypatch):
    def unavailable(*args):
        raise OSError(errno.ELOOP, "synthetic open refusal")

    monkeypatch.setattr(file_sources, "_open_canonical_fd", unavailable)
    manifest = _mgr(tmp_path)
    assert manifest.save_original("note.txt", tmp_path / "note.txt") is None
    assert not manifest.originals_dir.exists()


def test_original_copy_skips_a_read_fault_without_creating_outputs(tmp_path, monkeypatch, caplog):
    def missing_descriptor(*args):
        raise OSError(errno.EIO, "synthetic verification I/O error")

    file_os = SimpleNamespace(**{**vars(file_sources.os), "readlink": missing_descriptor})
    monkeypatch.setattr(file_sources, "os", file_os)
    manifest = _mgr(tmp_path)
    file = tmp_path / "note.txt"
    file.write_text("fixture text")
    assert manifest.save_original("note.txt", file) is None
    assert not manifest.originals_dir.exists()
    assert "Could not read optional knowledge original" in caplog.text


def test_original_copy_skips_a_staging_preparation_fault(tmp_path, monkeypatch, caplog):
    def unavailable(*args, **kwargs):
        raise OSError(errno.ENOSPC, "synthetic staging preparation error")

    monkeypatch.setattr("genesis.knowledge.manifest.tempfile", SimpleNamespace(NamedTemporaryFile=unavailable))
    manifest = _mgr(tmp_path)
    file = tmp_path / "note.txt"
    file.write_text("fixture text")
    assert manifest.save_original(file.name, file) is None
    assert list(manifest.originals_dir.iterdir()) == []
    assert "Could not prepare optional knowledge original" in caplog.text

def test_file_origin_is_exclusive_across_independent_managers(tmp_path, monkeypatch):
    monkeypatch.setattr(tree_index, "_INDICES_DIR", tmp_path / "indices")
    barrier = Barrier(2)
    origins = [tmp_path / "one.txt", tmp_path / "two.txt"]
    publish = file_sources.atomic_write_text

    def publish_together(*args, **kwargs):
        barrier.wait(5)
        return publish(*args, **kwargs)

    monkeypatch.setattr(file_sources, "atomic_write_text", publish_together)

    def claim(origin):
        try:
            check_file_origin(_mgr(tmp_path), "note.txt", origin, reserve=True)
        except FileSourceError:
            return None
        return origin

    with ThreadPoolExecutor(max_workers=2) as workers:
        winner, = [origin for origin in workers.map(claim, origins) if origin is not None]

    check_file_origin(_mgr(tmp_path), "note.txt", winner, reserve=True)
    other, = set(origins) - {winner}
    with pytest.raises(FileSourceError, match="different file origin"):
        check_file_origin(_mgr(tmp_path), "note.txt", other)
    claims = list((_mgr(tmp_path).root / "file-origins").iterdir())
    claim_file, = claims
    assert str(tmp_path) not in claim_file.read_text()
    assert claim_file.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("artifact", ["extracted", "original", "tree", "corrupt-manifest"])
def test_orphan_file_artifacts_are_legacy_and_cannot_get_a_claim(tmp_path, monkeypatch, artifact):
    indices = tmp_path / "indices"
    monkeypatch.setattr(tree_index, "_INDICES_DIR", indices)
    manager = _mgr(tmp_path)
    source = "retained.txt"
    key = manager.source_hash(source)
    paths = {
        "extracted": manager.sources_dir / f"{key}.md",
        "original": manager.originals_dir / f"{key}.TXT",
        "tree": indices / f"{key}.json",
        "corrupt-manifest": manager.manifest_path,
    }
    path = paths[artifact]
    path.parent.mkdir(parents=True)
    path.write_text("retained fixture")

    with pytest.raises(FileSourceError, match="file origin"):
        check_file_origin(manager, source, tmp_path / source, reserve=True)

    assert not (manager.root / "file-origins").exists()
    assert path.read_text() == "retained fixture"


def test_a_lone_tree_index_tmp_does_not_block_a_claim(tmp_path, monkeypatch):
    # A crash between writing the .tmp and replacing the .json leaves only the .tmp,
    # which nothing reads, so it is not a stored record and must not lock the key.
    indices = tmp_path / "indices"
    monkeypatch.setattr(tree_index, "_INDICES_DIR", indices)
    manager = _mgr(tmp_path)
    source = tmp_path / "retained.txt"
    source.write_text("fixture")
    leftover = indices / f"{manager.source_hash(str(source))}.tmp"
    leftover.parent.mkdir(parents=True)
    leftover.write_text("torn")

    check_file_origin(manager, str(source), source, reserve=True)

    assert len(list((manager.root / "file-origins").iterdir())) == 1
    assert leftover.read_text() == "torn"


@pytest.mark.parametrize("damage", ["[]", '{"truncated": '])
@pytest.mark.parametrize("spelling", ["relative", "self-named", "already-claimed"])
def test_an_unreadable_manifest_refusal_names_how_to_recover(tmp_path, monkeypatch, spelling, damage):
    monkeypatch.setattr(tree_index, "_INDICES_DIR", tmp_path / "indices")
    manager = _mgr(tmp_path)
    origin = tmp_path.resolve() / "note.txt"
    source = "note.txt" if spelling == "relative" else str(origin)
    if spelling == "already-claimed":
        # The key was claimed while the manifest was readable; a writer must still refuse.
        check_file_origin(manager, source, origin, reserve=True)
    claims = sorted((manager.root / "file-origins").glob("*"))
    manager.manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manager.manifest_path.write_text(damage)
    with pytest.raises(FileSourceError) as refused:
        check_file_origin(manager, source, origin, reserve=True)
    assert str(refused.value) == file_sources.MANIFEST_UNREADABLE
    assert "knowledge/manifest.json is restored" in file_sources.describe_file_source_error(refused.value, "note.txt")
    assert sorted((manager.root / "file-origins").glob("*")) == claims


def test_original_copy_accepts_a_relative_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("note.txt").write_text("fixture text")
    copied = _mgr(tmp_path).save_original("note.txt", Path("note.txt"))
    assert copied is not None and copied.read_text() == "fixture text"


def _add(mgr: ManifestManager, source: str, unit_ids: list[str]) -> None:
    mgr.add_source(
        source,
        source_type="text",
        extracted_path=mgr.sources_dir / f"{ManifestManager.source_hash(source)}.md",
        unit_ids=unit_ids,
    )


def test_remove_unit_from_multi_unit_source_keeps_entry(tmp_path: Path):
    """Removing one unit of a multi-unit source leaves the source registered."""
    mgr = _mgr(tmp_path)
    _add(mgr, "doc.txt", ["u1", "u2", "u3"])
    assert mgr.remove_unit("u2") is True
    assert mgr.has_source("doc.txt") is True
    assert mgr.get_units_for_source("doc.txt") == ["u1", "u3"]


def test_remove_last_unit_tombstones_source(tmp_path: Path):
    """Removing the last live unit deletes the entry so re-ingest is unblocked."""
    mgr = _mgr(tmp_path)
    _add(mgr, "doc.txt", ["only"])
    assert mgr.remove_unit("only") is True
    assert mgr.has_source("doc.txt") is False


def test_remove_all_units_sequentially_tombstones(tmp_path: Path):
    """The entry survives until the LAST unit is removed, then tombstones."""
    mgr = _mgr(tmp_path)
    _add(mgr, "doc.txt", ["u1", "u2"])
    assert mgr.remove_unit("u1") is True
    assert mgr.has_source("doc.txt") is True
    assert mgr.remove_unit("u2") is True
    assert mgr.has_source("doc.txt") is False


def test_remove_unit_not_found_returns_false(tmp_path: Path):
    """A unit_id belonging to no entry is a no-op returning False."""
    mgr = _mgr(tmp_path)
    _add(mgr, "doc.txt", ["u1"])
    assert mgr.remove_unit("nope") is False
    assert mgr.get_units_for_source("doc.txt") == ["u1"]


def test_remove_unit_idempotent(tmp_path: Path):
    """A second delete of the same unit_id is a harmless no-op (False)."""
    mgr = _mgr(tmp_path)
    _add(mgr, "doc.txt", ["u1", "u2"])
    assert mgr.remove_unit("u1") is True
    assert mgr.remove_unit("u1") is False
    assert mgr.get_units_for_source("doc.txt") == ["u2"]


def test_remove_unit_leaves_no_units_extracted_entry_untouched(tmp_path: Path):
    """A legitimately-empty `no_units_extracted` entry is never matched/tombstoned."""
    mgr = _mgr(tmp_path)
    _add(mgr, "empty.txt", [])  # add_source(..., unit_ids=None) writes []
    assert mgr.has_source("empty.txt") is True
    assert mgr.remove_unit("whatever") is False
    assert mgr.has_source("empty.txt") is True


def test_remove_unit_only_affects_matching_source(tmp_path: Path):
    """Removal is scoped to the source that owns the unit_id."""
    mgr = _mgr(tmp_path)
    _add(mgr, "a.txt", ["a1", "a2"])
    _add(mgr, "b.txt", ["b1"])
    assert mgr.remove_unit("a1") is True
    assert mgr.get_units_for_source("a.txt") == ["a2"]
    assert mgr.get_units_for_source("b.txt") == ["b1"]


def test_remove_unit_persists_across_reload(tmp_path: Path):
    """The tombstone must be written to disk, not just the in-memory cache."""
    mgr = _mgr(tmp_path)
    _add(mgr, "doc.txt", ["u1"])
    assert mgr.remove_unit("u1") is True
    fresh = _mgr(tmp_path)  # new instance → reads manifest.json from disk
    assert fresh.has_source("doc.txt") is False


def test_remove_unit_partial_removal_persists_across_reload(tmp_path: Path):
    """A non-tombstoning removal also persists the shortened unit_ids to disk."""
    mgr = _mgr(tmp_path)
    _add(mgr, "doc.txt", ["u1", "u2"])
    assert mgr.remove_unit("u1") is True
    fresh = _mgr(tmp_path)
    assert fresh.get_units_for_source("doc.txt") == ["u2"]


# ─── content-hash idempotency (gate move: re-ingest changed content) ──────────


def test_add_source_persists_content_hash(tmp_path: Path):
    """add_source stores an optional content_hash that survives a reload and
    drives has_unchanged_source."""
    mgr = _mgr(tmp_path)
    mgr.add_source(
        "doc.txt",
        source_type="text",
        extracted_path=mgr.sources_dir / f"{ManifestManager.source_hash('doc.txt')}.md",
        unit_ids=["u1"],
        content_hash="abc123",
    )
    fresh = _mgr(tmp_path)  # reload from disk
    assert fresh.has_unchanged_source("doc.txt", "abc123") is True
    assert fresh.has_unchanged_source("doc.txt", "different") is False


def test_has_unchanged_source_unknown_source_is_false(tmp_path: Path):
    """A never-ingested source is trivially 'changed' (needs ingest)."""
    mgr = _mgr(tmp_path)
    assert mgr.has_unchanged_source("never.txt", "abc") is False


def test_has_unchanged_source_false_without_stored_hash(tmp_path: Path):
    """A pre-existing entry with NO content_hash (legacy add_source) reads as
    changed, so it re-distills exactly once and then stabilizes."""
    mgr = _mgr(tmp_path)
    _add(mgr, "doc.txt", ["u1"])  # legacy add: no content_hash persisted
    assert mgr.has_source("doc.txt") is True
    assert mgr.has_unchanged_source("doc.txt", "anyhash") is False
