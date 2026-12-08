"""The document tools bind a pre-origin PDF record themselves and explain a real conflict."""

import importlib

from genesis.knowledge import tree_index
from genesis.knowledge.file_sources import ORIGIN_CONFLICT, check_file_origin
from genesis.knowledge.manifest import ManifestManager


def _documents(tmp_path, monkeypatch, uploads):
    documents = importlib.import_module("genesis.mcp.memory.documents")
    manifest = ManifestManager(tmp_path / "knowledge")
    monkeypatch.setattr(documents, "ManifestManager", lambda: manifest)
    monkeypatch.setattr(tree_index, "_INDICES_DIR", tmp_path / "indices")

    class PageIndex:
        async def upload_document(self, path, *, verified):
            verified.reserve()
            uploads.append(path)
            return "pi-synthetic"

        async def get_tree(self, doc_id):
            return {"result": []}

    monkeypatch.setattr(documents, "_get_tree_client", PageIndex)
    pdf = tmp_path / "old.pdf"
    pdf.write_text("synthetic PDF fixture")
    return documents, manifest, pdf.resolve()


async def test_document_index_binds_a_record_stored_under_the_pdfs_own_path(tmp_path, monkeypatch):
    uploads = []
    documents, manifest, origin = _documents(tmp_path, monkeypatch, uploads)
    # A record saved before file origins were tracked, with no claim and no tree.
    manifest.save_extracted_text(str(origin), "old extraction", "pdf")

    tool = await documents.mcp.get_tool("document_index")
    result = await tool.fn(path=str(origin))

    assert result["status"] == "indexed" and uploads == [str(origin)]
    check_file_origin(manifest, str(origin), origin)  # bound to its own file


async def test_document_index_names_the_reconcile_command_for_a_conflict(tmp_path, monkeypatch):
    uploads = []
    documents, manifest, origin = _documents(tmp_path, monkeypatch, uploads)
    check_file_origin(manifest, str(origin), tmp_path / "another-file.pdf", reserve=True)

    tool = await documents.mcp.get_tool("document_index")
    result = await tool.fn(path=str(origin))

    assert result["error"].startswith(ORIGIN_CONFLICT)
    assert "reconcile_source --source" in result["error"]
    # The tool resolves the path, so the relative-name advice never applies here.
    assert "absolute path" not in result["error"]
    assert uploads == []
