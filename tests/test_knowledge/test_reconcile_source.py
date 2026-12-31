"""Operator-led recovery for stored file sources without an origin claim."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from genesis.knowledge import tree_index
from genesis.knowledge.file_sources import FileSourceError, check_file_origin
from genesis.knowledge.manifest import ManifestManager
from genesis.knowledge.reconcile_source import reconcile_file_origin


def _run(home: Path, source: str, file: Path, *options: str):
    return subprocess.run(
        [sys.executable, "-m", "genesis.knowledge.reconcile_source",
         "--source", source, "--file", str(file), *options],
        env={**os.environ, "HOME": str(home)}, capture_output=True, text=True, timeout=20,
    )


def test_command_previews_then_binds_only_the_legacy_claim(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    note = tmp_path / "note.txt"
    note.write_text("owned source")
    source = "note.txt"
    manifest = ManifestManager(home / ".genesis" / "knowledge")
    extracted = manifest.save_extracted_text(source, "retained fixture", "text")
    manifest.add_source(source, source_type="text", extracted_path=extracted, unit_ids=["prior-unit"])
    before = manifest.manifest_path.read_bytes()
    claims = manifest.root / "file-origins"
    key = manifest.source_hash(source)

    preview = _run(home, source, note)

    assert preview.returncode == 0, preview.stderr
    assert json.loads(preview.stdout) == {
        "status": "preview", "source": source, "origin": str(note),
        "key": key, "evidence": "manifest", "document_path_key": False,
    }
    assert not claims.exists()
    applied = _run(home, source, note, "--apply")
    assert applied.returncode == 0, applied.stderr
    assert json.loads(applied.stdout)["status"] == "reconciled"
    claim, = claims.iterdir()
    assert claim.name == key and claim.stat().st_mode & 0o777 == 0o600
    assert manifest.manifest_path.read_bytes() == before
    assert extracted.read_text() == "retained fixture"
    assert note.read_text() == "owned source"
    repeated = _run(home, source, note, "--apply")
    assert repeated.returncode == 0, repeated.stderr
    assert json.loads(repeated.stdout)["status"] == "already_reconciled"
    check_file_origin(manifest, source, note)


@pytest.mark.parametrize("artifact", ["tombstone", "tree", "original"])
def test_reconcile_retained_artifact_without_manifest_row(tmp_path, monkeypatch, artifact):
    manifest = ManifestManager(tmp_path / "knowledge")
    monkeypatch.setattr(tree_index, "_INDICES_DIR", tmp_path / "indices")
    file = tmp_path / ("report.pdf" if artifact == "tree" else "note.txt")
    file.write_text("synthetic replacement content")
    source = str(file) if artifact == "tree" else file.name
    if artifact == "tombstone":
        existing = manifest.save_extracted_text(source, "legacy bytes", "text")
        manifest.add_source(source, source_type="text", extracted_path=existing, unit_ids=["unit"])
        assert manifest.remove_unit("unit")
    elif artifact == "tree":
        existing = tree_index.save_tree_index(source, "pi-synthetic", {})
    else:
        existing = manifest.save_original(source, file)
    before = existing.read_bytes()

    result = reconcile_file_origin(manifest, source, file, apply=True)

    assert result["status"] == "reconciled"
    assert result["evidence"] == ("extracted" if artifact == "tombstone" else artifact)
    assert result["document_path_key"] is (artifact == "tree")
    assert existing.read_bytes() == before
    assert not manifest.has_source(source)
    check_file_origin(manifest, source, file)


@pytest.mark.parametrize("problem", ["unregistered", "missing-file", "wrong-tree-source", "manually-corrupt-record"])
def test_reconcile_refuses_without_creating_a_claim(tmp_path, monkeypatch, problem):
    manifest = ManifestManager(tmp_path / "knowledge")
    monkeypatch.setattr(tree_index, "_INDICES_DIR", tmp_path / "indices")
    file = tmp_path / "report.pdf"
    if problem != "missing-file":
        file.touch()
    source = str(file)
    if problem == "wrong-tree-source":
        artifact = tree_index.save_tree_index(source, "pi-synthetic", {})
        record = json.loads(artifact.read_text())
        record["source"] = "unrelated fixture"
        artifact.write_text(json.dumps(record))
    if problem == "manually-corrupt-record":
        manifest.save_extracted_text(source, "legacy bytes", "pdf")
        manifest.manifest_path.write_text(json.dumps({manifest.source_hash(source): None}))

    with pytest.raises(FileSourceError):
        reconcile_file_origin(manifest, source, file, apply=True)
    assert not (manifest.root / "file-origins").exists()


def test_apply_never_claims_when_verification_cannot_close(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from genesis.knowledge import reconcile_source

    @contextmanager
    def failed_close(*args, **kwargs):
        yield
        raise OSError("synthetic verification close error")

    manifest = ManifestManager(tmp_path / "knowledge")
    file = tmp_path / "note.txt"
    file.touch()
    manifest.save_extracted_text(file.name, "legacy bytes", "text")
    monkeypatch.setattr(reconcile_source, "open_verified_file", failed_close)

    with pytest.raises(FileSourceError, match="could not be verified"):
        reconcile_file_origin(manifest, file.name, file, apply=True)

    assert not (manifest.root / "file-origins").exists()


@pytest.mark.parametrize("tree_state", ["directory", "incomplete"])
def test_apply_refuses_invalid_tree_beside_readable_legacy_manifest(tmp_path, monkeypatch, tree_state):
    manifest = ManifestManager(tmp_path / "knowledge")
    indices = tmp_path / "indices"
    indices.mkdir()
    monkeypatch.setattr(tree_index, "_INDICES_DIR", indices)
    file = tmp_path / "report.pdf"
    file.touch()
    source = str(file)
    extracted = manifest.save_extracted_text(source, "legacy bytes", "pdf")
    manifest.add_source(source, source_type="pdf", extracted_path=extracted)
    tree = indices / f"{manifest.source_hash(source)}.json"
    if tree_state == "directory":
        tree.mkdir()
    else:
        tree.write_text(json.dumps({"source": source, "doc_id": "pi-synthetic", "tree": {}}))

    with pytest.raises(FileSourceError):
        reconcile_file_origin(manifest, source, file, apply=True)
    assert not (manifest.root / "file-origins").exists()


def test_apply_refuses_duplicate_legacy_metadata(tmp_path):
    manifest = ManifestManager(tmp_path / "knowledge")
    file = tmp_path / "note.txt"
    file.touch()
    source = file.name
    extracted = manifest.save_extracted_text(source, "legacy bytes", "text")
    key = manifest.source_hash(source)
    entry = json.dumps({"source": source, "extracted_path": str(extracted)})
    manifest.manifest_path.write_text(f'{{"{key}": null, "{key}": {entry}}}')

    with pytest.raises(FileSourceError, match="duplicate keys"):
        reconcile_file_origin(manifest, source, file, apply=True)
    assert not (manifest.root / "file-origins").exists()
