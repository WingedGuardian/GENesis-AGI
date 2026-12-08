"""Read-location changes preserve ordinary manifest, cache and tree identities."""

import hashlib
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from genesis.knowledge import file_sources
from genesis.knowledge.file_sources import check_file_origin
from genesis.knowledge.manifest import ManifestManager
from genesis.knowledge.orchestrator import KnowledgeOrchestrator
from genesis.knowledge.processors.base import ProcessedContent
from genesis.knowledge.processors.registry import ContentProcessorRegistry
from genesis.knowledge.processors.text import TextProcessor
from genesis.knowledge.reconcile_source import reconcile_file_origin


def orchestrator(tmp_path, processor=None, *, extension=".txt", tree=None):
    registry = ContentProcessorRegistry()
    registry.register_extensions(processor or TextProcessor(), [extension, ".md"])
    distill = AsyncMock(return_value=[])
    pipeline = type("SyntheticPipeline", (), {"distill": distill, "last_extraction_ratio": 1})()
    manifest = ManifestManager(root=tmp_path / "manifest")
    return KnowledgeOrchestrator(registry=registry, manifest=manifest, distillation=pipeline,
                                 tree_index_client=tree), manifest, distill


@pytest.mark.parametrize("spelling", ["absolute", "relative"])
async def test_a_legacy_key_whose_file_is_gone_serves_its_cache(tmp_path, monkeypatch, spelling):
    # As before origins were tracked: nothing is read or written, so no claim is needed.
    monkeypatch.chdir(tmp_path)
    missing = tmp_path.resolve() / "retired.txt"
    source = str(missing) if spelling == "absolute" else missing.name
    orch, manifest, distill = orchestrator(tmp_path)
    extracted = manifest.save_extracted_text(source, "retained fixture", "text")
    manifest.add_source(source, source_type="text", extracted_path=extracted, unit_ids=["prior-unit"])
    before = manifest.manifest_path.read_bytes()

    result = await orch.ingest_source(source, project_type="synthetic")

    assert result.error is None and result.source_type == "cached"
    assert result.unit_ids == ["prior-unit"]
    assert not (manifest.root / "file-origins").exists()
    assert manifest.manifest_path.read_bytes() == before
    assert extracted.read_text() == "retained fixture"
    assert manifest.get_units_for_source(source) == ["prior-unit"]
    distill.assert_not_awaited()


async def test_a_legacy_key_that_names_its_own_file_binds_itself(tmp_path):
    actual = tmp_path.resolve() / "kept.txt"
    actual.write_text("current note")
    source = str(actual)
    orch, manifest, distill = orchestrator(tmp_path)
    extracted = manifest.save_extracted_text(source, "older note", "text")
    manifest.add_source(source, source_type="text", extracted_path=extracted, unit_ids=["prior-unit"])

    result = await orch.ingest_source(source, project_type="synthetic")

    assert result.error is None
    assert distill.await_args.args[0].text == "current note"
    check_file_origin(manifest, source, actual)  # the key now carries its own claim
    assert len(list((manifest.root / "file-origins").iterdir())) == 1


async def test_a_legacy_key_spelled_through_a_link_still_needs_its_binding(tmp_path):
    actual = tmp_path.resolve() / "real.txt"
    actual.write_text("linked note")
    link = tmp_path.resolve() / "link.txt"
    link.symlink_to(actual)
    source = str(link)
    orch, manifest, distill = orchestrator(tmp_path)
    extracted = manifest.save_extracted_text(source, "older note", "text")
    manifest.add_source(source, source_type="text", extracted_path=extracted, unit_ids=["prior-unit"])

    result = await orch.ingest_source(source, project_type="synthetic")

    assert result.error.startswith(file_sources.ORIGIN_CONFLICT)
    assert "reconcile_source --source" in result.error
    distill.assert_not_awaited()


async def test_missing_path_with_parent_segments_cannot_ingest_existing_file(tmp_path):
    actual = tmp_path / "note.txt"
    actual.write_text("synthetic note")
    path = tmp_path / "missing" / ".." / actual.name
    orch, manifest, distill = orchestrator(tmp_path)

    result = await orch.ingest_source(str(path), project_type="synthetic")

    assert result.error and "Processing failed" in result.error
    assert manifest.list_sources() == []
    distill.assert_not_awaited()


async def test_reconciled_ordinary_batch_recovers_legacy_keys(tmp_path, monkeypatch):
    caller = tmp_path / "caller"
    folder = caller / "notes"
    folder.mkdir(parents=True)
    monkeypatch.chdir(caller)
    orch, manifest, distill = orchestrator(tmp_path)
    for name, text in [("stable.txt", "retained"), ("changed.txt", "new")]:
        file = folder / name
        file.write_text(text)
        source = str(Path("notes") / name)
        extracted = manifest.save_extracted_text(source, "retained", "text")
        manifest.add_source(source, source_type="text", extracted_path=extracted,
                            unit_ids=["prior-unit"], content_hash=hashlib.sha256(b"retained").hexdigest()[:32])
        reconcile_file_origin(manifest, source, file, apply=True)

    changed, stable = await orch.ingest_batch("notes", project_type="synthetic")

    assert changed.error is None and changed.source == "notes/changed.txt"
    assert stable.source == "notes/stable.txt" and stable.unit_ids == ["prior-unit"]
    assert stable.quality_flags == ["duplicate_source"]
    distill.assert_awaited_once()
    assert distill.await_args.args[0].text == "new"
    assert {record["source"] for record in manifest.list_sources()} == {changed.source, stable.source}
@pytest.mark.parametrize("explicit", [False, True], ids=["ordinary", "split-read"])
@pytest.mark.parametrize("state", ["fresh", "unchanged", "changed", "no-hash", "unreachable"])
async def test_original_cache_and_copied_bytes_follow_read_location(tmp_path, monkeypatch, explicit, state):
    caller, server = tmp_path / "caller", tmp_path / "server"
    caller.mkdir()
    server.mkdir()
    actual = caller / "note.txt"
    actual.write_text("CALLER current")
    (server / "note.txt").write_text("SERVER collision")
    orch, manifest, distill = orchestrator(tmp_path)
    if state != "fresh":
        check_file_origin(manifest, "note.txt", actual.resolve(), reserve=True)
        previous = "CALLER current" if state == "unchanged" else "previous content"
        extracted = manifest.save_extracted_text("note.txt", previous, "text")
        manifest.add_source("note.txt", source_type="text", extracted_path=extracted,
                            unit_ids=["prior-unit"], content_hash=None if state == "no-hash" else
                            hashlib.sha256(previous.encode()).hexdigest()[:32])
    if state == "unreachable":
        actual.unlink()  # The owned fixture only; leave server lookalike in place.
    monkeypatch.chdir(server if explicit else caller)
    result = await orch.ingest_source("note.txt", project_type="synthetic",
                                      **({"read_path": str(actual)} if explicit else {}))
    assert result.source == "note.txt"
    assert [row["source"] for row in manifest.list_sources()] == ["note.txt"]
    if state in {"unchanged", "unreachable"}:
        assert result.unit_ids == ["prior-unit"] and result.source_type == "cached"
        assert manifest.get_units_for_source("note.txt") == ["prior-unit"]
        distill.assert_not_awaited()
        if state == "unreachable":
            assert result.quality_flags == ["duplicate_source", "source_unreachable_served_cache"]
    else:
        content = distill.await_args.args[0]
        assert content.text == "CALLER current" and content.source_path == "note.txt"
        saved = manifest.list_sources()[0]
        assert Path(saved["extracted_path"]).read_text() == "CALLER current"
        assert Path(saved["original_path"]).read_text() == "CALLER current"


@pytest.mark.parametrize("explicit", [False, True], ids=["ordinary", "split-read"])
@pytest.mark.parametrize("spelling", ["", ".", "folder", "link"])
async def test_batch_spelling_order_extensions_and_symlink_policy(tmp_path, monkeypatch, explicit, spelling):
    caller, server = tmp_path / "caller", tmp_path / "server"
    caller.mkdir()
    server.mkdir()
    actual = caller if spelling in {"", "."} else caller / "folder"
    actual.mkdir(exist_ok=True)
    if spelling == "link":
        (caller / "link").symlink_to(actual, target_is_directory=True)
        actual = caller / "link"
    names = ["a.txt", "b.TXT", "nested/c.md"]
    for name in names + ["ignore.xyz"]:
        file = actual / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("CALLER " + name)
    (actual / "file-link.txt").symlink_to(actual / "a.txt")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "not-traversed.txt").write_text("OUTSIDE")
    (actual / "directory-link").symlink_to(outside, target_is_directory=True)
    orch, manifest, distill = orchestrator(tmp_path)
    monkeypatch.chdir(server if explicit else caller)
    results = await orch.ingest_batch(spelling, project_type="synthetic",
                                      **({"read_directory": str(actual)} if explicit else {}))
    identities = [str(Path(spelling) / name) for name in names]
    assert [row.source for row in results] == identities
    assert {row["source"] for row in manifest.list_sources()} == set(identities)
    assert [(call.args[0].source_path, call.args[0].text) for call in distill.await_args_list] == [
        (identity, "CALLER " + name) for identity, name in zip(identities, names, strict=True)]


@pytest.mark.parametrize("explicit", [False, True], ids=["ordinary", "split-read"])
async def test_omitted_keyword_retains_custom_processor_source(tmp_path, explicit):
    class Processor:
        async def process(self, source):
            return ProcessedContent("synthetic text", source_path="processor-owned-origin", source_type="text")

        def can_handle(self, source):
            return True

    orch, _, distill = orchestrator(tmp_path, Processor())
    identity = str(tmp_path / "identity.txt")
    actual = tmp_path / "read.txt" if explicit else Path(identity)
    actual.touch()
    await orch.ingest_source(identity, project_type="synthetic",
                             **({"read_path": str(actual)} if explicit else {}))
    assert distill.await_args.args[0].source_path == (identity if explicit else "processor-owned-origin")


async def test_alias_keeps_presented_filename_but_reads_the_bound_origin(tmp_path):
    actual = tmp_path / "document.payload"
    actual.write_text("owned note")
    alias = tmp_path / "note.TXT"
    alias.symlink_to(actual)
    orch, manifest, distill = orchestrator(tmp_path)

    result = await orch.ingest_source(str(alias), project_type="synthetic")

    assert result.error is None
    content = distill.await_args.args[0]
    assert content.source_path == str(alias)
    assert content.metadata["filename"] == "note.TXT" and content.metadata["extension"] == ".TXT"
    original = Path(manifest.list_sources()[0]["original_path"])
    assert original.suffix == ".TXT" and original.read_text() == "owned note"
    check_file_origin(manifest, str(alias), actual.resolve())


@pytest.mark.parametrize("location", [
    "inside", "inside-link", "inside-search-only", "inside-verification-error", "inside-origin-refused",
    "outside", "escaping-link",
])
@pytest.mark.parametrize("explicit", [False, True], ids=["ordinary", "split-read"])
async def test_tree_keys_and_home_guard_use_the_correct_values(tmp_path, monkeypatch, explicit, location):
    from genesis.knowledge import tree_index

    home = tmp_path / "home"
    home.mkdir()
    scratch = tmp_path / "staging"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GENESIS_BIG_TMP", str(scratch))
    monkeypatch.setattr(tree_index, "_INDICES_DIR", tmp_path / "indices")
    target = home if location.startswith("inside") else tmp_path
    if location in {"inside-link", "inside-search-only"}:
        target = home / "nested"
        target.mkdir()
    actual = target / "read.pdf"
    actual.write_text("CALLER PDF fixture")
    if location.endswith("-link"):
        (home / "read.pdf").symlink_to(actual)
        actual = home / "read.pdf"
    caller = actual.parent
    server = tmp_path / "server"
    server.mkdir()
    (server / "read.pdf").write_text("SERVER PDF collision")
    if location == "inside-origin-refused":
        refuse = Mock(side_effect=file_sources.FileSourceError("synthetic refused origin"))
        monkeypatch.setattr(tree_index, "open_verified_file", refuse)
    if location == "inside-verification-error":
        missing_proc_entry = Mock(side_effect=FileNotFoundError(2, "synthetic descriptor verification error"))
        worker_os = SimpleNamespace(**{**vars(file_sources.os), "readlink": missing_proc_entry})
        monkeypatch.setattr(file_sources, "os", worker_os)

    class PDF:
        async def process(self, source):
            return ProcessedContent(Path(source).read_text(), source_type="pdf", source_path=source,
                                    metadata={"page_count": 30})

        def can_handle(self, source):
            return True

    submissions = []

    def submit_document(path):
        file = Path(path).absolute()
        submissions.append((file, file.read_bytes(), stat.S_IMODE(file.stat().st_mode)))
        return {"doc_id": "pi-synthetic"}

    sdk = SimpleNamespace(
        submit_document=Mock(side_effect=submit_document),
        get_document=Mock(return_value={"status": "completed"}),
        get_tree=Mock(return_value={"result": []}),
    )
    tree = tree_index.TreeIndexClient.__new__(tree_index.TreeIndexClient)
    tree._client = sdk
    orch, manifest, _ = orchestrator(tmp_path, PDF(), extension=".pdf", tree=tree)
    monkeypatch.chdir(server if explicit else caller)
    if location == "inside-search-only":
        target.chmod(0o100)
    try:
        result = await orch.ingest_source("read.pdf", project_type="synthetic",
                                          **({"read_path": str(actual)} if explicit else {}))
    finally:
        if location == "inside-search-only":
            target.chmod(0o700)
    if location in {"inside", "inside-link", "inside-search-only"}:
        assert result.tree_index_doc_id == "pi-synthetic"
        sdk.submit_document.assert_called_once()
        (staged, data, mode), = submissions
        assert staged.is_relative_to(scratch)
        assert staged.name == "read.pdf"
        assert data == b"CALLER PDF fixture"
        assert mode == 0o600
        assert not staged.parent.exists()
        assert tree_index.load_tree_index("read.pdf")["doc_id"] == "pi-synthetic"
        assert manifest.get_tree_index_doc_id("read.pdf") == "pi-synthetic"
        if explicit:
            assert tree_index.load_tree_index(str(actual)) is None
    else:
        assert result.tree_index_doc_id is None
        # Only a file outside HOME is skipped on purpose; any refusal inside it is a failure.
        assert ("tree_index_failed" in result.quality_flags) == location.startswith("inside")
        sdk.submit_document.assert_not_called()


@pytest.mark.parametrize("link", [False, True], ids=["file", "symlink"])
async def test_actual_pdf_extraction_keeps_original_identity_and_settles_pool(tmp_path, monkeypatch, link):
    import pymupdf

    from genesis.knowledge import pdf_extract
    from genesis.knowledge.processors.pdf import PDFProcessor

    caller, server = tmp_path / "caller", tmp_path / "server"
    caller.mkdir()
    server.mkdir()
    for folder, text in [(caller, "CALLER PDF content"), (server, "SERVER PDF collision")]:
        with pymupdf.open() as document:
            document.new_page().insert_text((72, 72), text)
            document.save(folder / "read.pdf")
    if link:
        (caller / "link.pdf").symlink_to(caller / "read.pdf")
        (server / "link.pdf").symlink_to(server / "read.pdf")
    identity = "link.pdf" if link else "read.pdf"
    orch, manifest, distill = orchestrator(tmp_path, PDFProcessor(), extension=".pdf")
    monkeypatch.chdir(server)
    try:
        result = await orch.ingest_source(identity, project_type="synthetic", read_path=str(caller / identity))
        assert result.error is None and result.source == identity
        content = distill.await_args.args[0]
        assert content.source_path == identity and "CALLER PDF content" in content.text
        assert "SERVER" not in content.text
        assert [row["source"] for row in manifest.list_sources()] == [identity]
        assert "CALLER PDF content" in Path(manifest.list_sources()[0]["extracted_path"]).read_text()
    finally:
        await pdf_extract.shutdown_pdf_pool()
    assert pdf_extract._pool is None


async def test_same_relative_name_from_a_second_directory_names_the_cure(tmp_path, monkeypatch):
    orch, manifest, distill = orchestrator(tmp_path)
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "notes.txt").write_text(f"{name} directory note")
    monkeypatch.chdir(tmp_path / "first")
    first = await orch.ingest_source("notes.txt", project_type="synthetic")
    monkeypatch.chdir(tmp_path / "second")

    collided = await orch.ingest_source("notes.txt", project_type="synthetic")
    absolute = await orch.ingest_source(str(tmp_path / "second" / "notes.txt"), project_type="synthetic")

    assert first.error is None
    assert collided.error.startswith(file_sources.ORIGIN_CONFLICT) and "absolute path" in collided.error
    assert "reconcile_source --source" in collided.error
    assert absolute.error is None
    assert [call.args[0].text for call in distill.await_args_list] == [
        "first directory note", "second directory note"]
    assert {record["source"] for record in manifest.list_sources()} == {
        "notes.txt", str(tmp_path / "second" / "notes.txt")}
