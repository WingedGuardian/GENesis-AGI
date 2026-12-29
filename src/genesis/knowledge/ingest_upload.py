"""Ingestion worker for dashboard uploads.

Thin bridge: updates DB status → calls KnowledgeOrchestrator.ingest_source →
updates DB status with results. Called via run_coroutine_threadsafe from the
upload route handler.

Supports two modes:
- "extract": Full distillation pipeline (chunk → LLM → knowledge units)
- "store": Store file content as a single knowledge unit (no LLM, instant)
"""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

from genesis.security.sanitizer import ContentSanitizer, ContentSource

logger = logging.getLogger(__name__)

# Module-level singleton (load_default_patterns() does filesystem I/O).
_SANITIZER = ContentSanitizer()

_COMPLETED_DIR = Path.home() / ".genesis" / "knowledge" / "completed"


async def run_ingest(
    upload_id: str,
    *,
    project_type: str,
    domain: str = "auto",
    purpose: list[str] | None = None,
    context: str = "",
    mode: str = "extract",
) -> None:
    """Run the ingestion pipeline for an uploaded file.

    Updates the knowledge_uploads row with results on completion or failure.
    Moves the file to the completed directory on success.
    """
    from genesis.db.crud import knowledge_uploads
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if rt.db is None:
        logger.error("DB not available for ingest upload %s", upload_id)
        return

    # Fetch upload record to get file_path. A transient DB error here (e.g. a
    # locked DB) previously propagated above the try/except below and stranded
    # the row in 'processing' until the next server restart (recovery only runs
    # at startup). Mark the row 'failed' instead so the dashboard reflects it
    # and the file can be retried.
    try:
        upload = await knowledge_uploads.get(rt.db, upload_id)
    except Exception as exc:
        logger.exception("Failed to load upload %s — marking failed", upload_id)
        try:
            await knowledge_uploads.update_status(
                rt.db, upload_id,
                status="failed",
                error_message=f"Upload lookup failed: {exc}",
            )
        except Exception:
            logger.exception(
                "Failed to mark upload %s failed after lookup error", upload_id
            )
        return
    if upload is None:
        logger.error("Upload %s not found in DB", upload_id)
        return

    file_path = upload["file_path"]
    filename = upload["filename"]

    try:
        incomplete: str | None = None
        if mode == "store":
            unit_ids = await _store_as_is(
                file_path, filename,
                project_type=project_type,
                domain=domain,
                purpose=purpose,
                context=context,
            )
        else:
            unit_ids, incomplete = await _extract_with_pipeline(
                upload_id, file_path,
                project_type=project_type,
                domain=domain,
                purpose=purpose,
                context=context,
            )

        # Move file to completed directory
        _move_to_completed(file_path, upload_id)

        # The stored units are kept and reported; what could not be stored is
        # said in error_message, never dropped behind a plain success.
        await knowledge_uploads.update_status(
            rt.db, upload_id,
            status="completed",
            unit_ids=unit_ids,
            error_message=incomplete,
        )

        logger.info(
            "Ingest completed for upload %s: %d units created (mode=%s)",
            upload_id, len(unit_ids), mode,
        )

    except Exception as exc:
        logger.exception("Ingest worker failed for upload %s", upload_id)
        try:
            await knowledge_uploads.update_status(
                rt.db, upload_id,
                status="failed",
                error_message=f"Internal error during ingestion: {exc}",
            )
        except Exception:
            logger.exception("Failed to update upload status after error")


async def _store_as_is(
    file_path: str,
    filename: str,
    *,
    project_type: str,
    domain: str,
    purpose: list[str] | None,
    context: str,
) -> list[str]:
    """Store file content as a single knowledge unit — no LLM, instant."""
    import uuid
    from datetime import UTC, datetime

    import genesis.mcp.memory_mcp as memory_mod

    memory_mod._require_init()
    assert memory_mod._store is not None  # noqa: S101 - type-narrowing invariant
    assert memory_mod._db is not None  # noqa: S101 - type-narrowing invariant

    from genesis.db.crud import knowledge as knowledge_crud

    # Read file content (cap at 2MB for single-unit storage)
    path = Path(file_path)
    if path.stat().st_size > 2 * 1024 * 1024:
        raise RuntimeError(
            "File too large for store-as-is mode (>2MB). "
            "Use 'Extract & distill' for large documents."
        )
    file_content = path.read_text(encoding="utf-8", errors="replace")

    # Injection-pattern scan (detect-and-log, fail-open). store-as-is bypasses
    # distillation, so there is no LLM to wrap here; the stored body's recall-
    # side boundary-wrapping is handled by the recall-side defense (separate PR).
    try:
        scan = _SANITIZER.sanitize(file_content, ContentSource.UNKNOWN)
        if scan.detected_patterns:
            # No file name in these logs: it can carry the credential itself.
            logger.warning(
                "Injection patterns in store-as-is upload: %s (risk=%.3f)",
                scan.detected_patterns, scan.risk_score,
            )
    except Exception as exc:
        # No exc_info: a traceback's message can repeat the file name or path.
        logger.warning("Injection scan failed for a store-as-is upload (fail-open): %s", type(exc).__name__)

    # Use context or filename as concept
    concept = context[:200] if context else filename

    # Determine domain
    effective_domain = domain if domain != "auto" else "general"

    unit_id = str(uuid.uuid4())
    now_iso = datetime.now(UTC).isoformat()
    purpose_json = json.dumps(purpose) if purpose else None
    embedding_model = getattr(
        memory_mod._store._embeddings, "model_name", "unknown"
    )

    # Build tags
    tags = [effective_domain, project_type, "stored-as-is"]
    if context:
        tags.append("user-context")

    # Store to Qdrant
    # WS-3: curated ingest is external_untrusted (authority tier, not
    # authorship); derived once, mirrored to both stores.
    from genesis.memory.provenance import derive_origin_class

    resolved_origin = derive_origin_class(
        source_pipeline="curated", collection="knowledge_base",
    )

    # #2426: the vector below is written BEFORE the database row, so a
    # credential upload goes through ingest_knowledge_unit instead, the
    # chokepoint that holds its content out, under an identifier taken from the
    # file name. Never refused.
    from genesis.db.crud.knowledge import holds_secret

    if holds_secret(project_type, effective_domain):
        from genesis.memory.knowledge_ingest import ingest_untrusted_credential

        unit_id = await ingest_untrusted_credential(
            store=memory_mod._store,
            db=memory_mod._db,
            content=file_content,
            # The whole file, exactly, is the held value: nothing in it is read
            # as a body (a "Value:" or "Tags:" line inside it is just text).
            held_value=file_content,
            held_detail="",
            project=project_type,
            domain=effective_domain,
            authority="curated",
            provenance={"source_doc": file_path, "source_pipeline": "curated"},
            # The WHOLE file name: the chokepoint masks a secret in it before
            # its own cap, so a cut here could leave part of one unmasked.
            concept=filename,
            tags_json=json.dumps(tags),
            purpose=purpose,
            ingestion_source=file_path,
            confidence=0.95,
            origin_class=resolved_origin,
            caveats=[f"User context: {context}"] if context else None,
        )
        logger.info("Stored credential upload as unit %s (held out)", unit_id)
        return [unit_id]
    from genesis.knowledge.lifetime import writer

    async with writer(memory_mod._db):
        qdrant_id = await memory_mod._store.store(
            file_content,
            f"knowledge:{project_type}/{effective_domain}",
            memory_type="knowledge",
            collection="knowledge_base",
            tags=tags,
            confidence=0.95,
            auto_link=False,
            source_pipeline="curated",
            origin_class=resolved_origin,
        )

        # Store to SQLite
        await knowledge_crud.insert(
            memory_mod._db,
            id=unit_id,
            project_type=project_type,
            domain=effective_domain,
            source_doc=file_path,
            concept=concept,
            body=file_content,
            relationships=None,
            caveats=json.dumps([f"User context: {context}"]) if context else None,
            tags=json.dumps(tags),
            confidence=0.95,
            ingested_at=now_iso,
            qdrant_id=qdrant_id,
            section_title=None,
            source_date=None,
            embedding_model=embedding_model,
            source_pipeline="curated",
            purpose=purpose_json,
            ingestion_source=file_path,
            origin_class=resolved_origin,
            _commit=True,
        )

    logger.info("Stored an upload as single unit %s (store-as-is mode)", unit_id)
    return [unit_id]


async def _extract_with_pipeline(
    upload_id: str,
    file_path: str,
    *,
    project_type: str,
    domain: str,
    purpose: list[str] | None,
    context: str,
) -> tuple[list[str], str | None]:
    """Run the full extraction pipeline with context injection: (the unit ids,
    why the ingest is incomplete or None)."""
    from genesis.db.crud import knowledge_uploads
    from genesis.mcp.memory.knowledge import _get_orchestrator
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    orchestrator = _get_orchestrator()

    async def _on_chunk_done(
        chunk_index: int, total_chunks: int, units: list,
    ) -> None:
        """Update chunk progress in DB after each chunk completes."""
        if rt.db is not None:
            await knowledge_uploads.update_chunk_progress(
                rt.db, upload_id,
                chunks_total=total_chunks,
            )

    result = await orchestrator.ingest_source(
        file_path,
        project_type=project_type,
        domain=domain,
        purpose=purpose,
        user_context=context if context else None,
        on_chunk_done=_on_chunk_done,
    )

    if result.error:
        raise RuntimeError(result.error)

    from genesis.knowledge.orchestrator import CREDENTIAL_NOT_STORED

    missing = [f for f in result.quality_flags if f.startswith(CREDENTIAL_NOT_STORED)]
    incomplete = None
    if missing:
        reasons = ", ".join(sorted({f[len(CREDENTIAL_NOT_STORED):] for f in missing}))
        incomplete = (
            f"Ingest incomplete: {len(missing)} credential unit(s) could not be stored "
            f"({reasons}); "
            + ("the other units were stored." if result.unit_ids else "no unit was stored.")
        )
        logger.warning("Upload %s ingested incomplete: %s", upload_id, incomplete)
    return result.unit_ids, incomplete


def _move_to_completed(file_path: str, upload_id: str) -> str:
    """Move an ingested file to the completed directory. Returns new path."""
    src = Path(file_path)
    if not src.exists():
        return file_path

    dest_dir = _COMPLETED_DIR / upload_id
    from genesis.dashboard._gate_paths import _touches_gate, created_by_mkdir

    # Creating a missing knowledge/ or completed/ can wake a dormant approval
    # gate overlay link that runs through it; leave the file in the inbox.
    if any(_touches_gate(path) for path in created_by_mkdir(dest_dir)):
        logger.warning(
            "Upload %s left in the inbox: creating %s would change the approval gate's files",
            upload_id, dest_dir,
        )
        return file_path
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    shutil.move(str(src), str(dest))

    # Clean up empty inbox directory
    inbox_dir = src.parent
    if inbox_dir.exists() and not any(inbox_dir.iterdir()):
        inbox_dir.rmdir()

    return str(dest)


async def recover_stale_processing() -> int:
    """Mark uploads stuck in 'processing' as failed.

    Called on server startup to recover from crashes during extraction.
    Returns the number of recovered uploads.
    """
    from datetime import UTC, datetime, timedelta

    from genesis.db.crud import knowledge_uploads
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if rt.db is None:
        return 0

    stale_cutoff = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
    stale = await knowledge_uploads.list_processing_before(rt.db, stale_cutoff)

    count = 0
    for upload in stale:
        await knowledge_uploads.update_status(
            rt.db, upload["id"],
            status="failed",
            error_message="Interrupted by server restart",
        )
        logger.warning(
            "Recovered stale upload %s (%s) — marked as failed",
            upload["id"], upload.get("filename", "?"),
        )
        count += 1

    if count:
        logger.info("Recovered %d stale processing uploads", count)
    return count
