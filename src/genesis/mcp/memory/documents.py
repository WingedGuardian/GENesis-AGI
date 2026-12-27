"""MCP tools for PageIndex tree-based document querying.

Provides document_index, document_query, and document_delete tools
on the genesis-memory FastMCP server.
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from pathlib import Path

from genesis.knowledge.file_sources import (
    FileSourceError,
    check_file_origin,
    describe_file_source_error,
)
from genesis.knowledge.manifest import ManifestManager

from ..memory import mcp

logger = logging.getLogger(__name__)


_tree_client_cache: object | None = None
_tree_client_checked = False


def _get_tree_client():
    """Lazy-create and cache a TreeIndexClient. Returns None if not configured."""
    global _tree_client_cache, _tree_client_checked
    if not _tree_client_checked:
        from genesis.knowledge.tree_index import get_client

        _tree_client_cache = get_client()
        _tree_client_checked = True
    return _tree_client_cache


def _cached_document(origin: Path) -> dict | None:
    from genesis.knowledge.tree_index import load_tree_index

    source = str(origin)
    cached = load_tree_index(source)
    if cached:
        check_file_origin(ManifestManager(), source, origin, legacy_read=True)
    return cached


async def _index_document(client, origin: Path) -> tuple[str, dict]:
    from genesis.knowledge.tree_index import VerifiedTreeInput, save_tree_index

    source = str(origin)
    manifest = ManifestManager()
    await asyncio.to_thread(check_file_origin, manifest, source, origin)
    claim = partial(check_file_origin, manifest, source, origin, reserve=True)
    doc_id = await client.upload_document(source, verified=VerifiedTreeInput(origin, reserve=claim))
    tree = await client.get_tree(doc_id)
    save_tree_index(source, doc_id, tree)
    return doc_id, tree


@mcp.tool()
async def document_index(path: str) -> dict:
    """Index a large document via PageIndex for tree-based querying.

    NOT for storing knowledge — use knowledge_ingest_source for that.
    This tool enables structured querying of PDFs and long documents
    that are too large to read directly via the Read tool.

    Builds a hierarchical tree index for structure-aware retrieval —
    better than chunk+embed for long, structured documents.

    Returns the doc_id and a summary of the tree structure.
    Use document_query to ask questions about the indexed document.

    For large PDFs, processing may take 1-3 minutes.

    Args:
        path: Path to the PDF file.
    """
    resolved = Path(path).expanduser().resolve()
    if not resolved.exists():
        return {"error": f"File not found: {path}"}
    if resolved.suffix.lower() != ".pdf":
        return {"error": "Only PDF files are supported for tree indexing"}

    # Check cache first
    try:
        cached = await asyncio.to_thread(_cached_document, resolved)
    except FileSourceError as exc:
        return {"error": describe_file_source_error(exc, str(resolved))}
    if cached:
        return {
            "doc_id": cached["doc_id"],
            "source": cached["source"],
            "indexed_at": cached["indexed_at"],
            "tree_summary": _summarize_tree(cached["tree"]),
            "status": "cached",
        }

    client = _get_tree_client()
    if client is None:
        return {"error": "PageIndex not configured — set API_KEY_PAGEINDEX"}

    try:
        doc_id, tree = await _index_document(client, resolved)
        return {
            "doc_id": doc_id,
            "source": str(resolved),
            "tree_summary": _summarize_tree(tree),
            "status": "indexed",
        }
    except FileSourceError as exc:
        return {"error": describe_file_source_error(exc, str(resolved))}
    except Exception as exc:
        logger.error("document_index failed for %s: %s", path, exc)
        return {"error": str(exc)}


@mcp.tool()
async def document_query(
    question: str,
    path_or_doc_id: str,
) -> dict:
    """Ask a question about a document previously indexed with document_index.

    Uses PageIndex tree-based retrieval for structure-aware answers
    from large documents. Provide either a file path (auto-indexes if
    needed) or a doc_id from a previous document_index call. Returns
    an answer with page citations.

    Args:
        question: The question to ask about the document.
        path_or_doc_id: A file path or a PageIndex doc_id (starts with 'pi-').
    """
    client = _get_tree_client()
    if client is None:
        return {"error": "PageIndex not configured — set API_KEY_PAGEINDEX"}

    # Determine doc_id
    doc_id: str | None = None
    if path_or_doc_id.startswith("pi-"):
        doc_id = path_or_doc_id
    else:
        resolved = Path(path_or_doc_id).expanduser().resolve()
        try:
            cached = await asyncio.to_thread(_cached_document, resolved)
        except FileSourceError as exc:
            return {"error": describe_file_source_error(exc, str(resolved))}
        if cached:
            doc_id = cached["doc_id"]
        elif resolved.exists():
            if resolved.suffix.lower() != ".pdf":
                return {"error": "Only PDF files are supported for tree indexing"}
            # Auto-index
            try:
                doc_id, _ = await _index_document(client, resolved)
            except FileSourceError as exc:
                return {"error": describe_file_source_error(exc, str(resolved))}
            except Exception as exc:
                return {"error": f"Auto-indexing failed: {exc}"}
        else:
            return {"error": f"Not a valid doc_id or file path: {path_or_doc_id}"}

    try:
        response = await client.query_document(doc_id, question)
        choices = response.get("choices", [])
        answer = choices[0]["message"]["content"] if choices else ""
        return {
            "answer": answer,
            "citations": response.get("citations", []),
            "doc_id": doc_id,
            "usage": response.get("usage"),
        }
    except Exception as exc:
        # If doc_id is stale, the error will surface here
        logger.error("document_query failed for %s: %s", doc_id, exc)
        return {"error": str(exc), "doc_id": doc_id}


@mcp.tool()
async def document_delete(doc_id: str) -> dict:
    """Delete a document from PageIndex and remove local cache.

    Cleans up after finishing analysis of a temporarily indexed document.

    Args:
        doc_id: The PageIndex document ID to delete.
    """
    from genesis.knowledge.tree_index import (
        _INDICES_DIR,
    )

    client = _get_tree_client()
    if client is None:
        return {"error": "PageIndex not configured — set API_KEY_PAGEINDEX"}

    # Delete from cloud
    try:
        await client.delete_document(doc_id)
    except Exception as exc:
        logger.warning("Cloud delete failed for %s: %s", doc_id, exc)

    # Remove local cache matching this doc_id
    removed = False
    if _INDICES_DIR.exists():
        for f in _INDICES_DIR.glob("*.json"):
            try:
                import json

                data = json.loads(f.read_text())
                if data.get("doc_id") == doc_id:
                    f.unlink()
                    removed = True
                    break
            except Exception:
                continue

    return {
        "deleted": True,
        "doc_id": doc_id,
        "local_cache_removed": removed,
    }


def _summarize_tree(tree: dict) -> str:
    """Produce a concise summary of a tree structure."""
    result_nodes = tree.get("result", [])
    if not result_nodes:
        return "Empty tree"

    sections = []
    for node in result_nodes:
        title = node.get("title", "Untitled")
        page = node.get("page_index", "?")
        children = node.get("nodes", [])
        child_count = len(children)
        if child_count:
            sections.append(f"  {title} (p.{page}, {child_count} subsections)")
        else:
            sections.append(f"  {title} (p.{page})")

    return f"{len(result_nodes)} top-level sections:\n" + "\n".join(sections)
