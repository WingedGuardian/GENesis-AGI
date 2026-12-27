"""Tests for PageIndex tree-based document indexing."""

import asyncio
import threading
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from genesis.knowledge import file_sources, tree_index
from genesis.knowledge.file_sources import FileSourceError
from genesis.knowledge.tree_index import (
    VerifiedTreeInput,
    delete_tree_index,
    get_client,
    load_tree_index,
    save_tree_index,
)

# ------------------------------------------------------------------
# get_client() factory
# ------------------------------------------------------------------


def test_get_client_returns_none_without_key():
    """get_client() returns None when API key is not set."""
    with patch.dict("os.environ", {}, clear=True):
        assert get_client() is None


def test_get_client_returns_none_when_sdk_missing():
    """get_client() returns None when pageindex is not importable."""
    with patch.dict("os.environ", {"API_KEY_PAGEINDEX": "test-key"}), patch(
        "genesis.knowledge.tree_index.TreeIndexClient",
        side_effect=ImportError("no module"),
    ):
        assert get_client() is None


# ------------------------------------------------------------------
# save / load / delete round-trip
# ------------------------------------------------------------------


def test_save_load_roundtrip(tmp_path: Path):
    """save_tree_index and load_tree_index round-trip correctly."""
    with patch("genesis.knowledge.tree_index._INDICES_DIR", tmp_path):
        tree = {"result": [{"title": "Intro", "node_id": "0000", "page_index": 1}]}
        path = save_tree_index("/path/to/doc.pdf", "pi-test123", tree)

        assert path.exists()

        loaded = load_tree_index("/path/to/doc.pdf")
        assert loaded is not None
        assert loaded["doc_id"] == "pi-test123"
        assert loaded["tree"] == tree
        assert "indexed_at" in loaded


def test_load_returns_none_for_missing(tmp_path: Path):
    """load_tree_index returns None for non-existent source."""
    with patch("genesis.knowledge.tree_index._INDICES_DIR", tmp_path):
        assert load_tree_index("/nonexistent.pdf") is None


def test_delete_tree_index(tmp_path: Path):
    """delete_tree_index removes the cached file."""
    with patch("genesis.knowledge.tree_index._INDICES_DIR", tmp_path):
        save_tree_index("/path/to/doc.pdf", "pi-test", {})
        assert load_tree_index("/path/to/doc.pdf") is not None

        delete_tree_index("/path/to/doc.pdf")
        assert load_tree_index("/path/to/doc.pdf") is None


@pytest.mark.parametrize("kind", ["missing", "directory", "short-copy", "grown-copy"])
async def test_ingest_upload_skips_unavailable_input(tmp_path, monkeypatch, kind):
    home = tmp_path / "home"
    home.mkdir()
    staging = tmp_path / "staging"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GENESIS_BIG_TMP", str(staging))
    path = home / "report.pdf"
    if kind == "directory":
        path.mkdir()
    if kind.endswith("-copy"):
        source = BytesIO(b"synthetic")
        size = 100 if kind == "short-copy" else 1

        @contextmanager
        def opened_fixture(_, verified):
            with source:
                yield source, size

        monkeypatch.setattr(tree_index, "_open_ingest_pdf", opened_fixture)
    sdk = SimpleNamespace(submit_document=Mock())
    client = tree_index.TreeIndexClient.__new__(tree_index.TreeIndexClient)
    client._client = sdk

    with pytest.raises(tree_index.TreeIndexInputUnavailable):
        await client.upload_document(str(path), verified=VerifiedTreeInput(require_home=True))
    sdk.submit_document.assert_not_called()
    assert list(staging.glob("*")) == []
    if kind.endswith("-copy"):
        assert source.closed


async def test_ingest_upload_removes_staging_when_sdk_raises(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GENESIS_BIG_TMP", str(tmp_path / "staging"))
    source = tmp_path / "report.pdf"
    source.write_bytes(b"synthetic PDF")
    sdk = SimpleNamespace(submit_document=Mock(side_effect=RuntimeError("fixture upload error")))
    client = tree_index.TreeIndexClient.__new__(tree_index.TreeIndexClient)
    client._client = sdk

    with pytest.raises(RuntimeError, match="fixture upload error"):
        await client.upload_document(str(source), verified=VerifiedTreeInput(require_home=True))
    staged = Path(sdk.submit_document.call_args.args[0])
    assert staged.is_relative_to(tmp_path / "staging")
    assert not staged.parent.exists()
    assert source.read_bytes() == b"synthetic PDF"


async def test_explicit_index_stages_its_verified_origin_outside_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GENESIS_BIG_TMP", str(tmp_path / "staging"))
    source = tmp_path / "report.pdf"
    source.write_bytes(b"synthetic source")
    claim = Mock()

    def submit(path):
        claim.assert_called_once_with()
        assert Path(path).parent.parent == tmp_path / "staging"
        assert Path(path).read_bytes() == b"synthetic source"
        raise RuntimeError("synthetic provider result")

    client = tree_index.TreeIndexClient.__new__(tree_index.TreeIndexClient)
    client._client = SimpleNamespace(submit_document=Mock(side_effect=submit))
    with pytest.raises(RuntimeError, match="synthetic provider result"):
        await client.upload_document(str(source), verified=VerifiedTreeInput(source.resolve(), reserve=claim))
    client._client.submit_document.assert_called_once()
    assert list((tmp_path / "staging").iterdir()) == []


async def test_direct_empty_index_does_not_claim_or_submit(tmp_path):
    path = tmp_path / "empty.pdf"
    path.touch()
    client = tree_index.TreeIndexClient.__new__(tree_index.TreeIndexClient)
    client._client = SimpleNamespace(submit_document=Mock())
    claim = Mock()
    with pytest.raises(tree_index.TreeIndexInputUnavailable, match="empty"):
        await client.upload_document(str(path), verified=VerifiedTreeInput(path, reserve=claim))
    claim.assert_not_called()
    client._client.submit_document.assert_not_called()


async def test_direct_index_removes_staged_copy_after_ownership_refusal(tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    monkeypatch.setenv("GENESIS_BIG_TMP", str(staging))
    path = tmp_path / "report.pdf"
    path.write_bytes(b"owned PDF fixture")
    client = tree_index.TreeIndexClient.__new__(tree_index.TreeIndexClient)
    client._client = SimpleNamespace(submit_document=Mock())

    def refuse():
        staged, = staging.glob("*/report.pdf")
        assert staged.read_bytes() == b"owned PDF fixture"
        raise FileSourceError("synthetic ownership refusal")

    with pytest.raises(FileSourceError, match="synthetic ownership refusal"):
        await client.upload_document(str(path), verified=VerifiedTreeInput(path, reserve=refuse))
    client._client.submit_document.assert_not_called()
    assert list(staging.iterdir()) == []


@pytest.mark.parametrize("submit_fails", [False, True])
def test_staging_cleanup_preserves_the_submission_outcome(tmp_path, monkeypatch, caplog, submit_fails):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GENESIS_BIG_TMP", str(tmp_path / "staging"))
    source = tmp_path / "report.pdf"
    source.write_bytes(b"owned PDF fixture")

    class UnreliableCleanup(tree_index.tempfile.TemporaryDirectory):
        def cleanup(self):
            super().cleanup()
            raise OSError("synthetic cleanup error")

    monkeypatch.setattr(tree_index, "tempfile", SimpleNamespace(TemporaryDirectory=UnreliableCleanup))
    outcome = {"doc_id": "pi-synthetic"}
    submit = Mock(side_effect=RuntimeError("synthetic submission error") if submit_fails else None,
                  return_value=outcome)

    def run():
        return tree_index._submit_ingest_pdf(submit, str(source), VerifiedTreeInput(source, require_home=True))

    if submit_fails:
        with pytest.raises(RuntimeError, match="synthetic submission error"):
            run()
    else:
        assert run() is outcome
    assert "Could not remove PageIndex staging directory" in caplog.text
    assert list((tmp_path / "staging").iterdir()) == []
@pytest.mark.parametrize("mode", ["rb", "wb"])
async def test_ingest_worker_owns_descriptors_when_stream_setup_fails(tmp_path, monkeypatch, mode):
    source = tmp_path / "report.pdf"
    source.write_bytes(b"synthetic PDF")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GENESIS_BIG_TMP", str(tmp_path / "staging"))
    fdopen, close = tree_index.os.fdopen, tree_index.os.close
    failed = []
    closed = []

    def fail_setup(fd, access, **options):
        if access == mode:
            failed.append((fd, options.get("closefd")))
            raise OSError("synthetic stream setup error")
        return fdopen(fd, access, **options)

    def count_close(fd):
        if failed and fd == failed[0][0]:
            closed.append(fd)
        close(fd)

    worker_os = SimpleNamespace(**{**vars(tree_index.os), "fdopen": fail_setup, "close": count_close})
    monkeypatch.setattr(tree_index, "os", worker_os)
    monkeypatch.setattr(file_sources, "os", worker_os)
    client = tree_index.TreeIndexClient.__new__(tree_index.TreeIndexClient)
    client._client = SimpleNamespace(submit_document=Mock())
    try:
        with pytest.raises(OSError, match="synthetic stream setup error"):
            await client.upload_document(str(source), verified=VerifiedTreeInput(require_home=True))
        (fd, closefd), = failed
        assert closefd is False
        assert closed == [fd]
        client._client.submit_document.assert_not_called()
        assert list((tmp_path / "staging").glob("*")) == []
    finally:
        if failed and not closed:
            close(failed[0][0])


async def test_cancelled_ingest_upload_keeps_staging_until_worker_settles(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GENESIS_BIG_TMP", str(tmp_path / "staging"))
    source = tmp_path / "report.pdf"
    source.write_bytes(b"synthetic PDF")
    loop = asyncio.get_running_loop()
    arrived = asyncio.Queue()
    released = threading.Event()
    settled = asyncio.Event()

    def submit(path):
        loop.call_soon_threadsafe(arrived.put_nowait, Path(path))
        assert released.wait(10)
        return {"doc_id": "pi-synthetic"}

    sdk = SimpleNamespace(submit_document=Mock(side_effect=submit), get_document=Mock())
    client = tree_index.TreeIndexClient.__new__(tree_index.TreeIndexClient)
    client._client = sdk
    stage_and_submit = tree_index._submit_ingest_pdf

    def worker(submit, path, **kwargs):
        try:
            return stage_and_submit(submit, path, **kwargs)
        finally:
            loop.call_soon_threadsafe(settled.set)

    monkeypatch.setattr(tree_index, "_submit_ingest_pdf", worker)
    task = asyncio.create_task(client.upload_document(str(source), verified=VerifiedTreeInput(require_home=True)))
    try:
        staged = await asyncio.wait_for(arrived.get(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert staged.read_bytes() == b"synthetic PDF"
    finally:
        released.set()
        await asyncio.wait_for(settled.wait(), 10)
    assert not staged.parent.exists()
    sdk.submit_document.assert_called_once()
    sdk.get_document.assert_not_called()


# ------------------------------------------------------------------
# Orchestrator integration
# ------------------------------------------------------------------


async def test_orchestrator_skips_tree_index_when_no_client(tmp_path: Path):
    """Orchestrator skips tree indexing when tree_index_client is None."""
    from genesis.knowledge.distillation import DistillationPipeline
    from genesis.knowledge.manifest import ManifestManager
    from genesis.knowledge.orchestrator import KnowledgeOrchestrator
    from genesis.knowledge.processors.registry import ContentProcessorRegistry
    from genesis.knowledge.processors.text import TextProcessor

    registry = ContentProcessorRegistry()
    registry.register_extensions(TextProcessor(), [".txt"])
    distillation = DistillationPipeline(router=MagicMock())
    distillation.distill = AsyncMock(return_value=[])
    manifest = ManifestManager(root=tmp_path / "knowledge")

    orch = KnowledgeOrchestrator(
        registry=registry,
        distillation=distillation,
        manifest=manifest,
        tree_index_client=None,  # explicitly no client
    )

    file = tmp_path / "test.txt"
    file.write_text("Some content.")
    result = await orch.ingest_source(str(file), project_type="test")

    assert result.tree_index_doc_id is None
    assert "tree_index_failed" not in result.quality_flags


async def test_orchestrator_skips_tree_index_below_threshold(tmp_path: Path):
    """Orchestrator skips tree indexing for PDFs below page threshold."""
    from genesis.knowledge.distillation import DistillationPipeline
    from genesis.knowledge.manifest import ManifestManager
    from genesis.knowledge.orchestrator import KnowledgeOrchestrator
    from genesis.knowledge.processors.base import ProcessedContent
    from genesis.knowledge.processors.registry import ContentProcessorRegistry

    mock_processor = MagicMock()
    mock_processor.process = AsyncMock(return_value=ProcessedContent(
        text="short doc",
        metadata={"page_count": 5},  # below threshold
        source_type="pdf",
        source_path="/fake.pdf",
    ))

    registry = ContentProcessorRegistry()
    registry.get_processor = MagicMock(return_value=mock_processor)

    distillation = DistillationPipeline(router=MagicMock())
    distillation.distill = AsyncMock(return_value=[])
    manifest = ManifestManager(root=tmp_path / "knowledge")

    mock_tree_client = MagicMock()

    orch = KnowledgeOrchestrator(
        registry=registry,
        distillation=distillation,
        manifest=manifest,
        tree_index_client=mock_tree_client,
        tree_index_threshold=25,
    )

    source = tmp_path / "small.pdf"
    source.write_bytes(b"synthetic PDF")
    result = await orch.ingest_source(str(source), project_type="test")

    # Tree client should never have been called
    mock_tree_client.upload_document.assert_not_called()
    assert result.tree_index_doc_id is None


async def test_orchestrator_continues_on_tree_index_failure(tmp_path: Path):
    """Orchestrator continues normally when tree indexing fails."""
    from genesis.knowledge.distillation import DistillationPipeline
    from genesis.knowledge.manifest import ManifestManager
    from genesis.knowledge.orchestrator import KnowledgeOrchestrator
    from genesis.knowledge.processors.base import ProcessedContent
    from genesis.knowledge.processors.registry import ContentProcessorRegistry

    mock_processor = MagicMock()
    mock_processor.process = AsyncMock(return_value=ProcessedContent(
        text="long doc " * 1000,
        metadata={"page_count": 50},  # above threshold
        source_type="pdf",
        source_path=str(tmp_path / "big.pdf"),
    ))

    registry = ContentProcessorRegistry()
    registry.get_processor = MagicMock(return_value=mock_processor)

    distillation = DistillationPipeline(router=MagicMock())
    distillation.distill = AsyncMock(return_value=[])
    manifest = ManifestManager(root=tmp_path / "knowledge")

    # Tree client that fails
    mock_tree_client = MagicMock()
    mock_tree_client.upload_document = AsyncMock(
        side_effect=RuntimeError("PageIndex down")
    )

    # Create the fake file so Path(source).exists() is True
    big_pdf = tmp_path / "big.pdf"
    big_pdf.write_bytes(b"%PDF-1.4 fake")

    orch = KnowledgeOrchestrator(
        registry=registry,
        distillation=distillation,
        manifest=manifest,
        tree_index_client=mock_tree_client,
        tree_index_threshold=25,
    )

    # Mock Path.home() so the path traversal guard passes on CI
    # (tmp_path is under /tmp/ on CI, not under /home/runner/)
    with patch("genesis.knowledge.orchestrator.Path.home", return_value=tmp_path.parent):
        result = await orch.ingest_source(str(big_pdf), project_type="test")

    # Should complete without error, with tree_index_failed flag
    assert result.error is None
    assert "tree_index_failed" in result.quality_flags
    assert result.tree_index_doc_id is None
