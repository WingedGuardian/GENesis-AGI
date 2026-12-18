"""Knowledge ingestion orchestrator — ties processors, distillation, and storage together.

Provides the end-to-end pipeline: source -> processor -> extracted text ->
distillation -> knowledge units -> storage (SQLite + Qdrant).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import logging
import typing
from dataclasses import replace
from pathlib import Path

from genesis.knowledge import CREDENTIAL_NOT_STORED, RETRY_UNAVAILABLE, IngestResult
from genesis.knowledge.distillation import MIN_EXTRACTION_RATIO, DistillationPipeline
from genesis.knowledge.file_sources import (
    FileSourceError,
    check_file_origin,
    describe_file_source_error,
)
from genesis.knowledge.manifest import ManifestManager
from genesis.knowledge.processors.base import ContentProcessor, ProcessedContent
from genesis.knowledge.processors.registry import ContentProcessorRegistry
from genesis.knowledge.tree_index import TreeIndexOutsideHome, VerifiedTreeInput
from genesis.security.sanitizer import ContentSanitizer, ContentSource

logger = logging.getLogger(__name__)

#: Strong references to shielded compensation tasks until settlement. Cleanup
#: finishes before the owning request exits, retaining its database lease.
_BACKGROUND_COMPENSATIONS: set[asyncio.Task] = set()

# Module-level singleton (load_default_patterns() does filesystem I/O).
_SANITIZER = ContentSanitizer()
#: A distilled (non-credential) unit's concept is stored up to this long.
_MAX_CONCEPT = 200


class _CommittedBatchCloseError(Exception):
    """The batch committed; only connection teardown failed."""

    def __init__(self, unit_ids: list[str]) -> None:
        super().__init__("Connection teardown failed after the knowledge batch committed")
        self.unit_ids = list(unit_ids)


async def _settle_tree_task(tree_task: asyncio.Task | None) -> None:
    """Cancel an in-flight tree-index task and wait for it to finish."""
    if tree_task is not None:
        tree_task.cancel()
        # CancelledError is a BaseException, so suppress(Exception) alone
        # would let it escape and mask the caller's own error.
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await tree_task


def _restore_file_presentation(content: ProcessedContent, read_source: str, origin: Path) -> ProcessedContent:
    read_path = Path(read_source)
    metadata = dict(content.metadata)
    for key, actual, supplied in [
        ("filename", origin.name, read_path.name), ("extension", origin.suffix, read_path.suffix),
    ]:
        if metadata.get(key) == actual:
            metadata[key] = supplied
    source_path = read_source if content.source_path == str(origin) else content.source_path
    return replace(content, source_path=source_path, metadata=metadata)


def _resolve_file_input(path: Path) -> tuple[Path, OSError | None]:
    try:
        return path.resolve(strict=True), None
    except (FileNotFoundError, NotADirectoryError) as exc:
        # A missing path can match an established origin for cache fallback.
        # The approximate resolution is never used as a processor input.
        return path.resolve(), exc


def _claim_extracted_file(manifest: ManifestManager, source: str, origin: Path) -> None:
    try:
        current = origin.resolve()
    except (OSError, RuntimeError, ValueError):
        raise FileSourceError("File origin could not be resolved.") from None
    if current != origin:
        raise FileSourceError("File origin changed while reading the source.")
    check_file_origin(manifest, source, origin, reserve=True)


class KnowledgeOrchestrator:
    """Orchestrate the full knowledge ingestion pipeline."""

    def __init__(
        self,
        *,
        registry: ContentProcessorRegistry,
        distillation: DistillationPipeline,
        manifest: ManifestManager,
        tree_index_client: object | None = None,
        tree_index_threshold: int = 25,
    ) -> None:
        self._registry = registry
        self._distillation = distillation
        self._manifest = manifest
        self._store_lock = asyncio.Lock()
        self._tree_index = tree_index_client
        self._tree_index_threshold = tree_index_threshold

    async def ingest_source(
        self,
        source: str,
        *,
        project_type: str,
        domain: str = "auto",
        purpose: list[str] | None = None,
        user_context: str | None = None,
        on_chunk_done: typing.Callable | None = None,
        read_path: str | None = None,
    ) -> IngestResult:
        """Ingest source identity, optionally reading its file from read_path."""
        from genesis.knowledge.lifetime import writer

        # A separate lock from vector publication. Serialize source generations
        # across independently constructed orchestrators, including MCP workers.
        async with writer(path=self._manifest.root / "ingest-locks" / self._manifest.source_hash(source)):
            return await self._ingest_source(
                source, project_type=project_type, domain=domain, purpose=purpose,
                user_context=user_context, on_chunk_done=on_chunk_done, read_path=read_path,
            )

    async def _ingest_source(
        self, source: str, *, project_type: str, domain: str, purpose: list[str] | None,
        user_context: str | None, on_chunk_done: typing.Callable | None, read_path: str | None,
    ) -> IngestResult:
        from genesis.db.request_database import settle_resource_task
        from genesis.knowledge.credential_retry import (
            RetryReceipt,
            fingerprint,
            publish_source_generation,
            replay_credentials,
        )

        read_source = source if read_path is None else read_path
        # NB: dedup is content-hash based and runs AFTER extraction (the
        # "content-hash dedup gate" below). The old source-identity gate that lived
        # here was removed so a re-ingest with CHANGED content re-distills instead
        # of serving now-stale cached units.

        # 2. Find processor
        processor = self._registry.get_processor(source)
        if processor is None:
            return IngestResult(
                source=source,
                source_type="unknown",
                units_created=0,
                error=f"No processor found for source: {source}",
            )

        retry_enabled = project_type.strip().lower() == "reference"
        file_before = None
        try:
            receipt = await RetryReceipt.load(source)
            previous = self._manifest.source_record(source, include_tombstone=True)
            if receipt is not None:
                matching_generation = previous is not None and previous.get("retry_generation") == receipt.generation
                discarded = matching_generation and previous.get("tombstoned") and not await receipt.live_unit_ids()
                if discarded or (receipt.projected and not matching_generation):
                    await receipt.remove()
                    receipt = None
                    if previous is not None and previous.get("tombstoned"):
                        previous = None
        except Exception as exc:
            logger.warning("Could not inspect credential retry state (%s)", type(exc).__name__)
            return IngestResult(source, "error", 0, error="Credential retry state is unavailable.")
        managed = retry_enabled or receipt is not None or bool(previous and previous.get("retry_generation"))
        options = fingerprint(project_type, domain, purpose, user_context) if managed else None
        if retry_enabled or receipt is not None:
            file_before = await self._retry_file_revision(source, read_path)
            if (
                retry_enabled and receipt is not None and receipt.options == options and file_before is not None
                and receipt.file_digest == file_before[0]
            ):
                return await replay_credentials(
                    self._manifest, self._store_credential_unit, receipt, project_type=project_type, purpose=purpose,
                )

        try:
            content, origin = await self._prepare_ingest_input(source, read_path, processor)
        except FileSourceError as exc:
            return IngestResult(source, "error", 0, error=describe_file_source_error(exc, source))
        if isinstance(content, IngestResult):
            return content

        file_verified = False
        if origin is not None and file_before is not None:
            file_verified = file_before == await self._retry_file_revision(source, read_path)
        if receipt is not None and origin is not None and not file_verified:
            return IngestResult(
                source, content.source_type, 0, unit_ids=await receipt.live_unit_ids(),
                quality_flags=["credential_retry_source_unverified"],
            )
        empty_source = not content.text.strip()
        if empty_source and not (receipt or (previous and previous.get("retry_generation"))):
            return IngestResult(
                source=source,
                source_type=content.source_type,
                units_created=0,
                quality_flags=["empty_content"],
            )

        # Content-hash dedup gate (moved here from the top of the method). Now that
        # the text is extracted, short-circuit ONLY if the content is unchanged;
        # changed content falls through and re-distills. sha256[:32] mirrors the
        # content-hash pattern in recon/web_monitoring.py.
        content_hash = hashlib.sha256(content.text.encode()).hexdigest()[:32]
        processing_metadata = tuple(content.metadata.get(name) for name in (
            "title", "channel", "page_count", "duration", "source_date", "upload_date",
        ))
        revision = fingerprint(content.source_type, content.text, content.sections, processing_metadata) if retry_enabled else ""
        if (
            retry_enabled and receipt is not None and receipt.options == options and receipt.revision == revision
            and origin is None and receipt.file_digest is None
        ):
            return await replay_credentials(
                self._manifest, self._store_credential_unit, receipt, project_type=project_type, purpose=purpose,
            )
        # An incomplete entry with no receipt (its receipt could not be saved, so
        # no credential of it was committed) is never served from the cache, so
        # this request extracts the source again.
        if receipt is None and self._manifest.has_unchanged_source(source, content_hash, ingest_options=options):
            return IngestResult(
                source=source,
                source_type="cached",
                units_created=0,
                unit_ids=self._manifest.get_units_for_source(source),
                quality_flags=["duplicate_source"],
            )

        # 3a. Injection-pattern scan (detect-and-flag, NEVER block; fail-open).
        # content_source carries the trust-origin (URL vs local file) down to
        # distillation, which boundary-wraps each chunk so the LLM treats the
        # external text as data, not instructions. The scan here surfaces a
        # reviewable quality flag without ever aborting the ingest.
        content_source = (
            ContentSource.WEB_FETCH
            if source.startswith(("http://", "https://"))
            else ContentSource.UNKNOWN
        )
        scan_result = None
        try:
            scan_result = _SANITIZER.sanitize(content.text, content_source)
        except Exception:
            logger.warning(
                "Injection scan failed for %s (fail-open, ingest continues)",
                source,
                exc_info=True,
            )

        # 3b. Kick off tree indexing in parallel (if applicable)
        tree_task: asyncio.Task | None = None
        should_tree_index = (
            self._tree_index is not None
            and not source.startswith(("http://", "https://"))
            and content.source_type == "pdf"
            and content.metadata.get("page_count", 0) >= self._tree_index_threshold
        )
        if should_tree_index:
            # Bare create_task BY DESIGN (reflex A4 sweep, 2026-07-21): this
            # task is awaited downstream (_collect_tree_result) and
            # cancelled+awaited on every error path, so exceptions propagate
            # to the caller — tracked_task would double-report them.
            tree_task = asyncio.create_task(
                self._tree_index_source(source, read_path=read_source, origin=origin),
                name=f"tree-index-{Path(source).name}",
            )

        # 4-6. Save extracted text + optional original, then distill. If any of
        # these fail, or the request is cancelled, cancel the in-flight
        # tree-index task first so a failed ingest can't leak an orphaned
        # PageIndex upload (which polls for up to 300s), then re-raise. (The
        # storage and publication steps below settle it the same way.)
        # A chunk whose extraction failed yields no units rather than raising;
        # ``failed_chunks`` tells that apart from a chunk that holds nothing.
        failed_chunks: list[int] = []
        try:
            # 4. Save extracted text to disk
            extracted_path = self._manifest.save_extracted_text(
                source, content.text, content.source_type
            )

            # 5. Optionally save original
            original_path = None
            if origin is not None:
                original_path = self._manifest.save_original(source, origin, suffix=Path(read_source).suffix)

            # 6. Distill
            units = [] if empty_source else await self._distillation.distill(
                content,
                project_type=project_type,
                domain=domain,
                user_context=user_context,
                on_chunk_done=on_chunk_done,
                content_source=content_source,
                failures=failed_chunks,
            )
        except BaseException:
            await _settle_tree_task(tree_task)
            raise

        # 7. Store each unit
        quality_flags = []
        if not units:
            quality_flags.append("empty_content" if empty_source else "no_units_extracted")
        if failed_chunks:
            quality_flags.append("distillation_incomplete")
        can_retry = origin is None or file_verified
        # The generation this attempt publishes. A reference source's receipt
        # is saved before its first credential write (``_store_reference_units``)
        # and takes over the unit IDs of the source's earlier entry and receipt.
        carried = [
            *((previous or {}).get("unit_ids", [])), *(receipt.unit_ids if receipt is not None else []),
        ]
        generation = RetryReceipt(
            source, options, revision, file_before[0] if file_verified else None,
            content.source_type, str(extracted_path), str(original_path) if original_path else None,
            content_hash, [], [], [],
        )
        written_ahead = False
        unit_ids = []
        try:
            if units:
                async with self._store_lock:
                    if retry_enabled:
                        unit_ids, written_ahead = await self._store_reference_units(
                            units, generation, carried=carried, can_retry=can_retry, project_type=project_type,
                            source=source, content=content, purpose=purpose, flags=quality_flags,
                        )
                    else:
                        unit_ids = await self._store_units(
                            units,
                            project_type=project_type,
                            source=source,
                            content=content,
                            purpose=purpose,
                            flags=quality_flags,
                        )
        except _CommittedBatchCloseError as exc:
            # Commit is authoritative. Finish provenance with these exact ids;
            # never retry extraction or compensate a successfully stored batch.
            unit_ids = exc.unit_ids
            quality_flags.append("storage_teardown_failed")
            logger.warning("Committed storage teardown failed for %s: %s", source, exc.__cause__)
        except Exception as exc:
            logger.error("Storage failed for %s: %s", source, exc)
            # Cancel tree task to avoid orphaned upload
            await _settle_tree_task(tree_task)
            return IngestResult(
                source=source,
                source_type=content.source_type,
                units_created=0,
                error=f"Storage failed: {exc}",
            )
        except BaseException:
            await _settle_tree_task(tree_task)
            raise

        if units and scan_result and scan_result.detected_patterns:
            quality_flags.append(
                f"injection_patterns_detected:{len(scan_result.detected_patterns)}"
            )
            logger.warning(
                "Injection patterns in ingested source %s: %s (risk=%.3f)",
                source,
                scan_result.detected_patterns,
                scan_result.risk_score,
            )

        low_conf = [u for u in units if u.confidence < 0.5]
        if low_conf:
            quality_flags.append(f"{len(low_conf)}_low_confidence_units")

        # Flag thin extraction (output much smaller than input)
        if units and self._distillation.last_extraction_ratio < MIN_EXTRACTION_RATIO:
            quality_flags.append("thin_extraction")

        if not written_ahead:
            generation.unit_ids = unit_ids
        generation.source_flags = [
            flag for flag in quality_flags if not flag.startswith(CREDENTIAL_NOT_STORED)
            or flag == f"{CREDENTIAL_NOT_STORED}card_number"
        ]
        try:
            unit_ids, created_count = await settle_resource_task(asyncio.create_task(publish_source_generation(
                self._manifest, generation, managed=managed, can_retry=can_retry, flags=quality_flags,
                written_ahead=written_ahead, carried=carried,
                # A distillation that failed and yielded nothing stays retryable.
                # A partial failure is only flagged: extracting the source again
                # would write its other credentials again, and a reworded one
                # would be stored twice.
                incomplete=bool(failed_chunks) and not units,
            )))
        except Exception as exc:
            await _settle_tree_task(tree_task)
            logger.warning("Could not publish knowledge source provenance (%s)", type(exc).__name__)
            return IngestResult(
                source, content.source_type, 0, quality_flags=[*quality_flags, RETRY_UNAVAILABLE],
                error="Knowledge source provenance is unavailable.",
            )
        except BaseException:
            # Publication has settled; the cancellation propagates after the
            # tree-index task is cancelled and awaited, never left unowned.
            await _settle_tree_task(tree_task)
            raise

        # 9. Collect tree indexing result (if started)
        tree_doc_id = await self._collect_tree_result(tree_task, source, quality_flags)

        return IngestResult(
            source=source,
            source_type=content.source_type,
            units_created=created_count,
            unit_ids=unit_ids,
            quality_flags=quality_flags,
            tree_index_doc_id=tree_doc_id,
        )

    async def _retry_file_revision(self, source: str, read_path: str | None):
        from genesis.knowledge.credential_retry import file_revision

        if read_path is None and self._registry.get_url_processor(source) is not None:
            return None
        try:
            origin, missing = await asyncio.to_thread(_resolve_file_input, Path(read_path or source))
            if missing is not None:
                return None
            await asyncio.to_thread(check_file_origin, self._manifest, source, origin)
            return await asyncio.to_thread(file_revision, origin)
        except (OSError, RuntimeError, ValueError):
            # The regular processor path still applies the complete origin
            # policy and reports its ordinary error if the source is unusable.
            return None

    async def _prepare_ingest_input(
        self, source: str, read_path: str | None, processor: ContentProcessor,
    ) -> tuple[ProcessedContent | IngestResult, Path | None]:
        read_source = source if read_path is None else read_path
        origin = None
        unavailable = None
        if read_path is not None or self._registry.get_url_processor(source) is None:
            try:
                origin, unavailable = await asyncio.to_thread(_resolve_file_input, Path(read_source))
            except (OSError, RuntimeError, ValueError):
                raise FileSourceError("File origin could not be resolved.") from None
            # A missing file can only be served from its cache, which writes
            # nothing, so an unclaimed record is read as it was before origins.
            await asyncio.to_thread(
                check_file_origin, self._manifest, source, origin, legacy_read=unavailable is not None,
            )
        try:
            if unavailable is not None:
                raise unavailable
            content = await processor.process(str(origin) if origin is not None else read_source)
        except Exception as exc:
            return await self._failed_extraction(source, origin, exc, missing=unavailable is not None), origin
        if origin is not None:
            content = _restore_file_presentation(content, read_source, origin)
            if content.text.strip():
                await asyncio.to_thread(_claim_extracted_file, self._manifest, source, origin)
        if read_path is not None:
            content = replace(content, source_path=source)
        return content, origin

    async def _failed_extraction(
        self, source: str, origin: Path | None, exc: Exception, *, missing: bool = False,
    ) -> IngestResult:
        if not self._manifest.has_source(source):
            return IngestResult(source, "error", 0, error=f"Processing failed: {exc}")
        if origin is not None:
            # A contender may have claimed the key while extraction was active.
            await asyncio.to_thread(check_file_origin, self._manifest, source, origin, legacy_read=missing)
        logger.warning("Re-ingest of %s failed extraction (%s) — serving cached units", source, exc)
        flags = ["duplicate_source", "source_unreachable_served_cache"]
        entry = self._manifest.source_record(source)
        if entry and entry.get("incomplete"):
            flags.append("credential_retry_source_unverified")
        return IngestResult(
            source, "cached", 0, unit_ids=self._manifest.get_units_for_source(source),
            quality_flags=flags,
        )

    async def ingest_batch(
        self,
        directory: str,
        *,
        project_type: str,
        domain: str = "auto",
        purpose: list[str] | None = None,
        extensions: list[str] | None = None,
        read_directory: str | None = None,
    ) -> list[IngestResult]:
        """Ingest directory identities, optionally reading a separate location."""
        dir_path = Path(directory if read_directory is None else read_directory)
        if not dir_path.is_dir():
            return [
                IngestResult(
                    source=directory,
                    source_type="error",
                    units_created=0,
                    error=f"Not a directory: {directory}",
                )
            ]

        results: list[IngestResult] = []
        supported = set(extensions) if extensions else set(self._registry.supported_extensions())

        for file_path in sorted(dir_path.rglob("*")):
            if not file_path.is_file():
                continue
            # Skip symlinks to prevent traversal attacks and infinite recursion
            if file_path.is_symlink():
                continue
            if file_path.suffix.lower() not in supported:
                continue

            result = await self.ingest_source(
                str(file_path) if read_directory is None else str(Path(directory) / file_path.relative_to(dir_path)),
                project_type=project_type,
                domain=domain,
                purpose=purpose,
                **({"read_path": str(file_path)} if read_directory is not None else {}),
            )
            results.append(result)

        return results

    async def _collect_tree_result(
        self,
        tree_task: asyncio.Task | None,
        source: str,
        flags: list[str],
    ) -> str | None:
        """Await a tree indexing task and update manifest on success.

        Returns the doc_id on success, None on failure or if no task.
        """
        if tree_task is None:
            return None
        try:
            doc_id = await tree_task
            if doc_id:
                from genesis.knowledge.credential_retry import publish_manifest

                await publish_manifest(self._manifest.add_tree_index, source, doc_id=doc_id)
        except TreeIndexOutsideHome:
            return None
        except Exception as exc:
            logger.warning(
                "Tree indexing failed for %s (non-blocking): %s",
                source,
                exc,
            )
        else:
            if doc_id is not None:
                return doc_id
        flags.append("tree_index_failed")
        return None

    async def _tree_index_source(self, source: str, *, read_path: str, origin: Path | None) -> str | None:
        """Upload a document to PageIndex and save the tree index.

        Returns the doc_id on success, None on failure.
        """
        from genesis.knowledge.tree_index import save_tree_index

        doc_id = await self._tree_index.upload_document(
            read_path, verified=VerifiedTreeInput(origin, require_home=True),
        )
        tree = await self._tree_index.get_tree(doc_id)
        save_tree_index(source, doc_id, tree)
        logger.info("Tree index built for %s (doc_id=%s)", source, doc_id)
        return doc_id

    async def _store_units(
        self,
        units: list,
        *,
        project_type: str,
        source: str,
        content: ProcessedContent,
        purpose: list[str] | None,
        flags: list[str] | None = None,
    ) -> list[str]:
        """Store knowledge units via the existing knowledge_ingest MCP internals.

        ``flags`` (the caller's quality flags) records each credential unit that
        could not be stored, by reason only, never its content.

        Uses a batch SQLite transaction with Qdrant compensation on failure:
        if anything fails mid-batch, SQLite is rolled back and any Qdrant
        vectors written so far are deleted to prevent orphaned state.
        """
        # Import the memory module to access the store + CRUD
        import contextlib
        import uuid
        from datetime import UTC, datetime

        import genesis.mcp.memory_mcp as memory_mod
        from genesis.db.connection import get_raw_db
        from genesis.db.request_database import settle_resource_task
        from genesis.env import genesis_db_path
        from genesis.knowledge.lifetime import unreferenced, writer
        from genesis.qdrant.collections import delete_point

        memory_mod._require_init()
        assert memory_mod._store is not None  # noqa: S101 - type-narrowing invariant

        # #2426: the vectors below are stored BEFORE the database rows, so a
        # credential unit would reach the vector store with its value. Each one
        # goes through ingest_knowledge_unit instead, the chokepoint that holds
        # the value out, BEFORE the rest of the batch (so no batch outcome can
        # skip them); the batch is never refused.
        from genesis.db.crud.knowledge import holds_secret

        credential_units = [u for u in units if holds_secret(project_type, u.domain)]
        # A credential unit's concept reaches the chokepoint whole (it masks a
        # secret in it before its own cap); every other one is capped here.
        units = [
            dataclasses.replace(u, concept=u.concept[:_MAX_CONCEPT])
            for u in units if not holds_secret(project_type, u.domain)
        ]

        unit_ids: list[str] = []
        qdrant_ids: list[str] = []  # Track for compensation on failure
        purpose_json = json.dumps(purpose) if purpose else None
        now_iso = datetime.now(UTC).isoformat()
        embedding_model = getattr(memory_mod._store._embeddings, "model_name", "unknown")

        # Own the SQLite batch on a DEDICATED get_raw_db() connection (NOT the shared
        # memory_mod._db). On the shared SerializedConnection the lock releases between
        # ops, so a CONCURRENT MCP tool call's commit()/rollback() could durably commit
        # or discard this batch's partial units mid-run; an owned BEGIN IMMEDIATE …
        # COMMIT envelope isolates it and never touches another coroutine's transaction.
        # genesis_db_path() is resolved at call time (function-scope import) so the test
        # conftest redirect applies. NO app-level BUSY retry: get_raw_db already waits
        # out busy_timeout, and retrying the whole batch would re-issue (and orphan) the
        # per-unit Qdrant writes — a rare post-timeout BUSY instead fails cleanly through
        # the compensation path below.
        async def _drop_vectors(ids: list[str], why: str) -> None:
            """Delete Qdrant points ONLY, best-effort.

            For the SUPERSEDED path, which runs after a successful batch and is
            not compensation: every row that pointed at one of these old
            vectors is durably pointing at its replacement, so the points are
            garbage while the MemoryStore rows are not this helper's to judge.
            Failure paths use `_compensate`, which also removes the rows this
            batch wrote.
            """
            for qid in await unreferenced(memory_mod._store._db, ids):
                try:
                    delete_point(
                        memory_mod._store.qdrant_client,
                        collection="knowledge_base",
                        point_id=qid,
                    )
                except Exception:
                    logger.warning("Qdrant delete failed (%s) for %s", why, qid)

        async def _compensate(ids: list[str], why: str) -> None:
            """Undo this batch's MemoryStore writes, best-effort. ONE impl.

            Takes only ids this batch CREATED — see `created_ids`. A
            deduplicated id names a pre-existing memory that other
            `knowledge_units` rows already point at, and deleting it because a
            later step failed would destroy their vector (Codex P1, #1653).

            DELEGATES to `MemoryStore.delete()` rather than removing the point
            and a couple of tables by hand. An earlier version of this did the
            hand-rolled version and was wrong in two ways that only a complete
            delete gets right:

            * `store()` writes FIVE places (Qdrant, `memory_fts`,
              `memory_metadata`, `pending_embeddings`, `entity_mentions`).
              Removing two of them leaves the `pending_embeddings` row alive,
              and `embedding_recovery` then re-embeds the content and upserts
              a point for an ingest that was rolled back — the rollback
              resurrects itself.
            * When Qdrant is unavailable, `delete()` DEFERS and keeps the rows
              (`store.py:853-865`: "deferring to keep stores consistent (no
              orphan)"), leaving its write-ahead tombstone open as the durable
              retry record. Deleting the rows anyway would leave a live point
              holding the document text that no row names — manufacturing the
              exact ghost that method exists to prevent.

            Best-effort at the CALL level only: this runs while an ingest is
            already failing, so a compensation error is logged, never raised
            over the original cause.
            """
            for qid in await unreferenced(memory_mod._store._db, ids):
                try:
                    result = await memory_mod._store.delete(qid)
                except Exception:
                    logger.warning(
                        "Compensation delete failed (%s) for %s", why, qid,
                        exc_info=True,
                    )
                    continue
                if result.get("deferred"):
                    # Not a failure: Qdrant was unreachable, the tombstone is
                    # open, and the nightly reconcile lane drains it. Said out
                    # loud because the rows are still present meanwhile.
                    logger.warning(
                        "Compensation for %s (%s) DEFERRED — Qdrant "
                        "unavailable; tombstone left open for reconcile",
                        qid, why,
                    )

        async def _finish_compensation(why: str) -> None:
            """Settle cleanup before the request releases its database ownership.

            Reuse the DB cleanup primitive: shield level cancellation and defer
            repeated task.cancel() until completion. The caller re-raises its
            original failure, including the original cancellation.
            """
            compensation = asyncio.ensure_future(_compensate(created_ids, why))
            _BACKGROUND_COMPENSATIONS.add(compensation)
            compensation.add_done_callback(_BACKGROUND_COMPENSATIONS.discard)
            try:
                await settle_resource_task(compensation)
            except asyncio.CancelledError:
                pass  # Cleanup has settled. Preserve the original failure.
            except Exception:
                logger.warning("Compensation failed (%s)", why, exc_info=True)

        # WS-3: curated ingest is external_untrusted (authority tier, not
        # authorship); derived once, mirrored to both stores.
        from genesis.memory.provenance import derive_origin_class

        resolved_origin = derive_origin_class(
            source_pipeline="curated",
            collection="knowledge_base",
        )

        # Each credential unit is contained and tried twice; one that still
        # fails is recorded as a quality flag by reason, never by content, and
        # the rest of the document proceeds. A payment card number (#3172) is
        # the one intended refusal: not retried, and recorded the same way.
        credential_ids: list[str] = []
        for unit in credential_units:
            for attempt in (1, 2):
                try:
                    credential_ids.append(await self._store_credential_unit(
                        memory_mod, unit, project_type=project_type, source=source,
                        purpose=purpose, origin_class=resolved_origin,
                    ))
                    break
                except Exception as exc:
                    card = isinstance(exc, ValueError) and "payment card number" in str(exc)
                    if attempt == 2 or card:
                        reason = "card_number" if card else type(exc).__name__
                        logger.warning("A distilled credential unit was not stored (%s)", reason)
                        if flags is not None:
                            flags.append(f"{CREDENTIAL_NOT_STORED}{reason}")
                        break

        if not units:
            return credential_ids

        # PHASE 1 — every Qdrant write happens BEFORE the SQLite envelope opens,
        # and this ordering is the fix rather than a tidy-up.
        #
        # `MemoryStore.store` writes and commits through the SHARED memory
        # connection, not `own`. Called from inside `BEGIN IMMEDIATE` it asked
        # SQLite for the sole writer slot that this very coroutine was holding —
        # a self-deadlock that no other process could break, so it waited out
        # busy_timeout and raised on EVERY non-duplicate unit. Normal ingestion
        # failed, and failed in the worst possible place: `store` upserts to
        # Qdrant BEFORE its SQLite write, so the vector existed while the id it
        # returns was never assigned, and `qdrant_ids` — the compensation list —
        # never saw it. The batch rolled back leaving an orphaned vector nothing
        # could name.
        #
        # Hoisting it out fixes both at once. The envelope exists to isolate the
        # SQLite batch from a concurrent MCP commit; Qdrant is a different store
        # with no transaction to join (the code already called these writes
        # "non-transactional, immediate"), so it was never covered by it and
        # loses nothing by moving. Each id is appended the moment it exists, so a
        # failure anywhere after that has the full list to compensate with.
        # `created_ids` is the COMPENSABLE subset of `qdrant_ids`. The two
        # differ whenever exact-content deduplication matched: `qdrant_ids`
        # still needs every id, in order, because it is zipped against `units`
        # below to write each row's `qdrant_id` — but only the ids this batch
        # actually created may be deleted on failure.
        async with writer(path=genesis_db_path()):
            created_ids: list[str] = []
            try:
                for unit in units:
                    qdrant_id, was_created = await memory_mod._store.store_reporting_creation(
                            unit.body,
                            f"knowledge:{project_type}/{unit.domain}",
                            memory_type="knowledge",
                            collection="knowledge_base",
                            tags=unit.tags + [unit.domain, project_type],
                            confidence=unit.confidence,
                            auto_link=False,
                            source_pipeline="curated",
                            origin_class=resolved_origin,
                    )
                    qdrant_ids.append(qdrant_id)
                    if was_created:
                        created_ids.append(qdrant_id)
            except BaseException:
                logger.error(
                    "Qdrant write failed after %d/%d units from %s — compensating",
                    len(qdrant_ids),
                    len(units),
                    source,
                    exc_info=True,
                )
                await _finish_compensation("phase-1 failure")
                raise

            # PHASE 2 — the owned SQLite envelope. Nothing inside it writes through
            # another connection, so the writer slot it holds is uncontended by us.
            stale_ids: list[str] = []
            committed = False
            postcommit_interruption: BaseException | None = None
            try:
                async with contextlib.AsyncExitStack() as stack:
                    # ACQUISITION IS ITSELF A PHASE-2 FAILURE POINT, and it sits before
                    # the envelope's own guard. `get_raw_db` connects AND runs setup
                    # PRAGMAs, either of which can raise — by which time phase 1 has
                    # already made every unit's vector visible. Such an exception used
                    # to escape past both the rollback and `_drop_vectors`, so
                    # `ingest_source` reported zero stored units while the vectors
                    # stayed recallable with no `knowledge_units` row or manifest entry
                    # naming them: orphans nothing could find to clean up. Entering
                    # through the stack keeps the guard here without moving the
                    # envelope's body. (Codex P2, PR #1653.)
                    #
                    # Cancellation also owes cleanup for completed phase-1 writes.
                    # Post-commit connection-close errors are translated by the
                    # outer handler below.
                    try:
                        own = await stack.enter_async_context(get_raw_db(genesis_db_path()))
                    except BaseException:
                        logger.error(
                            "Owned connection unavailable after %d/%d vectors from %s — compensating",
                            len(qdrant_ids),
                            len(units),
                            source,
                            exc_info=True,
                        )
                        await _finish_compensation("phase-2 acquisition failure")
                        raise
                    try:
                        await own.execute("BEGIN IMMEDIATE")
                        for unit, qdrant_id in zip(units, qdrant_ids, strict=True):
                            # Existing unit? (idempotent re-ingestion). Reads on the owned conn
                            # see prior COMMITTED units (WAL) and this batch's own uncommitted
                            # upserts (same connection) — identical to the shared-conn behavior.
                            # The loop stays ONE pass for that reason: two units in a batch can
                            # share a unique key, and the second must see the first's
                            # uncommitted row rather than minting a second id for it.
                            existing = await memory_mod.knowledge.find_by_unique_key(
                                own,
                                project_type=project_type,
                                domain=unit.domain,
                                concept=unit.concept,
                            )
                            unit_id = existing["id"] if existing else str(uuid.uuid4())
                            old_qdrant_id = existing.get("qdrant_id") if existing else None

                            # DEFERRED, not done here. Deleting the superseded vector inside
                            # the transaction is irreversible while the row that points at it
                            # is not: a rollback after this line restores a row whose
                            # qdrant_id names a vector that no longer exists — the unit
                            # survives as un-retrievable, which is worse than the orphan the
                            # compensation path already handles. Collected and dropped only
                            # once the commit has made the new id the real one.
                            # `not in qdrant_ids`, not merely `!= qdrant_id`: with
                            # dedup, the id this row is superseding can be one ANOTHER
                            # unit in this same batch just stored. Comparing against
                            # only the current unit's id lets `_drop_vectors` delete it
                            # as "superseded" while a row this batch committed still
                            # points at it — the same class as the P1 above, one
                            # function away (PR #1653 merge audit).
                            if old_qdrant_id and old_qdrant_id not in qdrant_ids:
                                stale_ids.append(old_qdrant_id)

                            # Upsert to SQLite on the OWNED conn (_commit=False — batch txn)
                            actual_id, _inserted = await memory_mod.knowledge.upsert(
                                own,
                                id=unit_id,
                                project_type=project_type,
                                domain=unit.domain,
                                source_doc=source,
                                concept=unit.concept,
                                body=unit.body,
                                relationships=json.dumps(unit.relationships)
                                if unit.relationships
                                else None,
                                caveats=json.dumps(unit.caveats) if unit.caveats else None,
                                tags=json.dumps(unit.tags) if unit.tags else None,
                                confidence=unit.confidence,
                                ingested_at=now_iso,
                                qdrant_id=qdrant_id,
                                section_title=unit.section_title,
                                source_date=unit.source_date,
                                embedding_model=embedding_model,
                                source_pipeline="curated",
                                purpose=purpose_json,
                                ingestion_source=source,
                                origin_class=resolved_origin,
                                _commit=False,
                            )

                            unit_ids.append(actual_id)

                        # Single commit for all units in the batch (owned conn)
                        await own.commit()
                        committed = True

                        # NOW the superseded vectors are safe to drop: every row that
                        # pointed at one is durably pointing at its replacement.
                        await _drop_vectors(stale_ids, "superseded")

                    except BaseException as exc:
                        if committed:
                            if not isinstance(exc, Exception):
                                postcommit_interruption = exc
                            raise  # Durable success must never enter compensation.
                        # BaseException, not Exception. `asyncio.CancelledError` is a
                        # BaseException, so `except Exception` never saw a cancellation —
                        # and a cancellation is the one failure where compensation matters
                        # MOST, because `store()` upserts to Qdrant BEFORE its SQLite
                        # write. Cancelled mid-batch, the vectors exist, the batch rolls
                        # back, and nothing is left that knows their ids.
                        logger.error(
                            "Batch storage failed after %d/%d units (%d qdrant vectors) from %s — rolling back",
                            len(unit_ids),
                            len(units),
                            len(qdrant_ids),
                            source,
                            exc_info=True,
                        )
                        # Release the owned writer slot before MemoryStore.delete writes
                        # through its separate connection. A cancelled rollback wait is
                        # not sufficient evidence that the writer slot has been released.
                        with contextlib.suppress(BaseException):
                            await settle_resource_task(asyncio.ensure_future(own.rollback()))
                        # Never compensate stale ids restored by rollback, or dedup hits.
                        await _finish_compensation("batch rollback")

                        raise
            except Exception as exc:
                if postcommit_interruption is not None:
                    logger.warning("Connection teardown also failed after interruption: %s", exc)
                    raise postcommit_interruption from exc
                if committed:
                    raise _CommittedBatchCloseError(unit_ids + credential_ids) from exc
                raise

            unit_ids += credential_ids
            logger.info("Stored %d knowledge units from %s", len(unit_ids), source)
            return unit_ids

    async def _store_reference_units(
        self, units: list, generation, *, carried: list[str], can_retry: bool, project_type: str,
        source: str, content: ProcessedContent, purpose: list[str] | None, flags: list[str],
    ) -> tuple[list[str], bool]:
        """Store a reference source's units, its credentials behind a write-ahead receipt.

        The other units are stored first (``_store_units``). Then ``generation``
        is saved as the source's receipt with every credential unit pending,
        before any credential is written, and each credential is written with
        its acknowledgement in one transaction (``RetryAcknowledgement``). So a
        failed receipt save commits no credential, and a crash leaves a receipt
        that replays exactly the credentials not yet written. A unit the writer
        would refuse as a card number is never held and never sent to it; every
        other credential is. Without a verified revision (``can_retry`` False)
        nothing could replay, so the credentials are written directly and a
        failure is reported, never retried (``publish_source_generation``).
        Behind a written-ahead receipt, the credentials still pending are
        reported from the receipt at publication, not here.

        Returns the stored unit IDs, and whether the receipt was written ahead.
        """
        import genesis.mcp.memory_mcp as memory_mod
        from genesis.db.crud.knowledge import holds_secret
        from genesis.knowledge.credential_retry import (
            NOT_YET_WRITTEN,
            PendingCredential,
            RetryAcknowledgement,
            live_unit_ids,
        )
        from genesis.memory.provenance import derive_origin_class

        held = [unit for unit in units if holds_secret(project_type, unit.domain)]
        try:
            unit_ids = await self._store_units(
                [unit for unit in units if not holds_secret(project_type, unit.domain)],
                project_type=project_type, source=source, content=content, purpose=purpose, flags=flags,
            )
        except _CommittedBatchCloseError as exc:
            unit_ids = exc.unit_ids
            flags.append("storage_teardown_failed")
            logger.warning("Committed storage teardown failed for %s: %s", source, exc.__cause__)
        items = [PendingCredential.from_failure(unit, NOT_YET_WRITTEN, source=source) for unit in held]
        generation.pending = [item for item in items if item is not None]
        written_ahead = False
        blocked = None
        if generation.pending and can_retry:
            generation.unit_ids = list(dict.fromkeys([*await live_unit_ids(carried), *unit_ids]))
            try:
                await generation.save()
                written_ahead = True
            except Exception as exc:
                # Nothing is written: the next request retries from the saved
                # receipt, or extracts the source again when none is saved.
                blocked = type(exc).__name__
                logger.warning("Could not save credential retry state before writing (%s)", blocked)
        if not held:
            return unit_ids, written_ahead
        memory_mod._require_init()
        origin_class = derive_origin_class(source_pipeline="curated", collection="knowledge_base")
        for unit, item in zip(held, items, strict=True):
            if item is None or blocked is not None:
                # The writer would refuse a card (#3172), so it is never sent.
                reason = "card_number" if item is None else blocked
                if item is not None:
                    item.reason = reason
                flags.append(f"{CREDENTIAL_NOT_STORED}{reason}")
                continue
            ack = RetryAcknowledgement(source, generation.generation, item, self._manifest) if written_ahead else None
            for attempt in (1, 2):
                try:
                    unit_ids.append(await self._store_credential_unit(
                        memory_mod, item.unit if ack is not None else unit, project_type=project_type,
                        source=source, purpose=purpose, origin_class=origin_class, retry_ack=ack,
                    ))
                    generation.pending.remove(item)
                    break
                except Exception as exc:
                    card = isinstance(exc, ValueError) and "payment card number" in str(exc)
                    if attempt == 2 or card:
                        item.reason = "card_number" if card else type(exc).__name__
                        logger.warning("A distilled credential unit was not stored (%s)", item.reason)
                        if card or not written_ahead:
                            flags.append(f"{CREDENTIAL_NOT_STORED}{item.reason}")
                        break
        if not written_ahead:
            generation.unit_ids = unit_ids
        else:
            generation.unit_ids = list(dict.fromkeys([*generation.unit_ids, *unit_ids]))
        return unit_ids, written_ahead

    @staticmethod
    async def _store_credential_unit(
        memory_mod, unit, *, project_type: str, source: str,
        purpose: list[str] | None, origin_class: str, retry_ack=None,
    ) -> str:
        """Store one distilled credential unit through the hold-out chokepoint."""
        from genesis.knowledge.credential_retry import credential_provenance
        from genesis.memory.knowledge_ingest import ingest_untrusted_credential

        pending = retry_ack.pending if retry_ack is not None else None
        return await ingest_untrusted_credential(
            store=memory_mod._store,
            db=memory_mod._db,
            content=unit.body,
            # The whole distilled text is the held value: it is free text, and
            # nothing in it is read as a body (a "Value:" or "Tags:" line is text).
            held_value=unit.body,
            held_detail="",
            project=project_type,
            domain=unit.domain,
            authority="curated",
            provenance=pending.provenance if pending else credential_provenance(source, unit),
            concept=unit.concept,
            tags_json=pending.tags_json if pending else json.dumps(unit.tags) if unit.tags else None,
            purpose=purpose,
            ingestion_source=source,
            confidence=unit.confidence,
            origin_class=origin_class,
            relationships=unit.relationships or None,
            caveats=unit.caveats or None,
            **({"_retry_ack": retry_ack} if retry_ack is not None else {}),
        )
