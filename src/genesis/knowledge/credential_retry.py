"""Private retry receipts for already-distilled credential units."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from genesis import env
from genesis.db.connection import get_raw_db
from genesis.knowledge import CREDENTIAL_NOT_STORED, RETRY_UNAVAILABLE, IngestResult
from genesis.knowledge.distillation import KnowledgeUnit
from genesis.knowledge.file_sources import open_verified_file
from genesis.knowledge.lifetime import writer
from genesis.security.card_redaction import redact_text

if TYPE_CHECKING:
    from genesis.knowledge.manifest import ManifestManager

logger = logging.getLogger(__name__)
CURATED_PIPELINE = "curated"
RETRY_DISCARDED = "credential_retry_discarded"
RETRY_REBUILT = "credential_retry_rebuilt"


def fingerprint(*fields) -> str:
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def file_revision(origin: Path) -> tuple[str, tuple[int, int, int, int, int]]:
    """Hash a verified file, with a generation witness for its initial processing."""
    def version(st):
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    with open_verified_file(origin, root=Path(origin.anchor)) as (stream, _):
        before = os.fstat(stream.fileno())
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())

    if version(before) != version(after) or version(after) != version(origin.stat()):
        raise OSError("Source changed while computing a retry revision")
    return digest, version(after)


def credential_provenance(source: str, unit: KnowledgeUnit) -> dict:
    return {
        "source_doc": source,
        "source_pipeline": CURATED_PIPELINE,
        "section_title": unit.section_title,
        "source_date": unit.source_date,
    }


@dataclass
class PendingCredential:
    unit: KnowledgeUnit
    reason: str
    tags_json: str | None
    provenance: dict
    carded_name: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @classmethod
    def from_failure(cls, unit: KnowledgeUnit, reason: str, *, source: str) -> PendingCredential | None:
        """Validate the held body and apply card redaction to indexed side fields."""
        if redact_text(unit.body) != unit.body:
            return None
        from genesis.memory.knowledge_ingest import _redacted_like

        concept = redact_text(unit.concept)
        return cls(
            replace(
                unit,
                concept=concept,
                tags=[],
                relationships=_redacted_like(unit.relationships),
                caveats=_redacted_like(unit.caveats),
                section_title=None,
                source_date=None,
            ),
            reason,
            tags_json=redact_text(json.dumps(unit.tags)) if unit.tags else None,
            provenance=_redacted_like(credential_provenance(source, unit)),
            carded_name=concept != unit.concept,
        )


@dataclass
class RetryReceipt:
    source: str
    options: str | None
    revision: str
    file_digest: str | None
    source_type: str
    extracted_path: str
    original_path: str | None
    content_hash: str
    unit_ids: list[str]
    pending: list[PendingCredential]
    source_flags: list[str]
    projected: bool = False
    generation: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_ids: list[str] = field(default_factory=list)

    @classmethod
    async def load(cls, source: str, *, db=None) -> RetryReceipt | None:
        if db is None:
            path = env.genesis_db_path()
            if not path.is_file():
                return None
            async with get_raw_db(path) as conn:
                return await cls.load(source, db=conn)
        rows = await db.execute_fetchall(
            "SELECT receipt FROM knowledge_credential_retries WHERE source_key = ?", (fingerprint(source),),
        )
        if not rows:
            return None
        fields = json.loads(rows[0][0])
        fields["source"] = source
        for item in fields["pending"]:
            item["unit"] = KnowledgeUnit(**item["unit"])
        fields["pending"] = [PendingCredential(**item) for item in fields["pending"]]
        return cls(**fields)

    async def save(self, *, db=None) -> None:
        if db is None:
            async with get_raw_db(env.genesis_db_path()) as conn:
                await self.save(db=conn)
                await conn.commit()
            return
        fields = asdict(self)
        del fields["source"]
        await db.execute(
            "INSERT INTO knowledge_credential_retries (source_key, receipt) VALUES (?, ?) "
            "ON CONFLICT(source_key) DO UPDATE SET receipt = excluded.receipt",
            (fingerprint(self.source), json.dumps(fields, ensure_ascii=True)),
        )

    async def remove(self, *, db=None) -> None:
        if db is None:
            async with get_raw_db(env.genesis_db_path()) as conn:
                await self.remove(db=conn)
                await conn.commit()
            return
        await db.execute(
            "DELETE FROM knowledge_credential_retries WHERE source_key = ? AND json_extract(receipt, '$.generation') = ?",
            (fingerprint(self.source), self.generation),
        )

    async def live_unit_ids(self, *, db=None) -> list[str]:
        return await live_unit_ids(self.unit_ids, db=db)

    def is_tombstoned(self, manifest: ManifestManager) -> bool:
        entry = manifest.source_record(self.source, include_tombstone=True)
        return bool(entry and entry.get("tombstoned") and entry.get("retry_generation") == self.generation)

    @classmethod
    async def discard_deleted_source(cls, source: str, generation: str) -> None:
        async with get_raw_db(env.genesis_db_path()) as db:
            await db.execute("BEGIN IMMEDIATE")
            receipt = await cls.load(source, db=db)
            if receipt is not None and receipt.generation == generation and not await receipt.live_unit_ids(db=db):
                await receipt.remove(db=db)
            await db.commit()


async def live_unit_ids(unit_ids: list[str], *, db=None) -> list[str]:
    if db is None:
        async with get_raw_db(env.genesis_db_path()) as conn:
            return await live_unit_ids(unit_ids, db=conn)
    live = set()
    for start in range(0, len(unit_ids), 400):
        ids = unit_ids[start:start + 400]
        marks = ", ".join("?" for _ in ids)
        rows = await db.execute_fetchall(
            f"SELECT id FROM knowledge_units WHERE id IN ({marks})", ids,  # noqa: S608
        )
        live.update(row[0] for row in rows)
    return [unit_id for unit_id in unit_ids if unit_id in live]


async def project_unit_deletion(unit_id: str) -> bool:
    """Update provenance and retire empty source generations under the writer lock."""
    from genesis.knowledge.manifest import ManifestManager

    removed, tombstones = await asyncio.to_thread(ManifestManager().remove_unit_with_tombstones, unit_id)
    for source, generation in tombstones:
        await RetryReceipt.discard_deleted_source(source, generation)
    return removed


@dataclass(frozen=True)
class RetryAcknowledgement:
    source: str
    generation: str
    pending: PendingCredential
    manifest: ManifestManager

    async def _load_current(self, db) -> RetryReceipt:
        receipt = await RetryReceipt.load(self.source, db=db)
        if receipt is None or receipt.generation != self.generation or not any(
            item.id == self.pending.id for item in receipt.pending
        ):
            raise RuntimeError("Credential retry receipt changed before acknowledgement")
        if (receipt.unit_ids or receipt.is_tombstoned(self.manifest)) and not await receipt.live_unit_ids(db=db):
            raise RuntimeError("Credential retry source was discarded")
        return receipt

    async def verify_active(self) -> None:
        """Check durable ownership under the writer before external work."""
        async with get_raw_db(env.genesis_db_path()) as db:
            await self._load_current(db)

    async def _complete(self, db, receipt: RetryReceipt, unit_id: str, *, inserted: bool = False) -> None:
        receipt.pending = [item for item in receipt.pending if item.id != self.pending.id]
        if unit_id not in receipt.unit_ids:
            receipt.unit_ids.append(unit_id)
        if inserted:
            receipt.created_ids.append(unit_id)
        await receipt.save(db=db)
        await db.commit()

    async def acknowledge(self, unit_id: str) -> None:
        """Record a credential that the normal writer already found unchanged."""
        async with get_raw_db(env.genesis_db_path()) as db:
            await db.execute("BEGIN IMMEDIATE")
            await self._complete(db, await self._load_current(db), unit_id)

    async def publish(self, write_kwargs: dict) -> tuple[str, bool]:
        """Publish the credential and its acknowledgement in the same commit."""
        from genesis.db.crud import knowledge

        async with get_raw_db(env.genesis_db_path()) as db:
            await db.execute("BEGIN IMMEDIATE")
            receipt = await self._load_current(db)
            result = await knowledge.upsert(db, **write_kwargs, _commit=False, insert_only=True)
            await self._complete(db, receipt, result[0], inserted=result[1])
            return result


async def publish_source_generation(
    manifest: ManifestManager, generation: RetryReceipt, *, managed: bool, can_retry: bool, flags: list[str],
    lost: dict | None = None,
) -> tuple[list[str], int]:
    """Project a stored generation; ``lost`` is a replaced entry whose receipt was never saved."""

    # The same writer orders reference deletion and credential publication.
    # Refresh ownership here, after potentially lengthy extraction and storage.
    lock = writer(path=env.genesis_db_path()) if managed else contextlib.nullcontext()
    own = list(generation.unit_ids)
    carried: list[str] = []
    async with lock:
        prior = None
        if managed:
            if lost is not None:
                if lost.get("retry_generation"):
                    # Record this attempt's stored units on the generation it
                    # replaces first, so any later failure leaves them retirable.
                    await publish_manifest(
                        manifest.add_generation_units, generation.source, lost["retry_generation"], own,
                    )
                if generation.pending:
                    # A credential is still unwritten, and its older row may be
                    # the only copy. Retire nothing; carry the candidates forward.
                    carried = [unit_id for unit_id in lost.get("generation_unit_ids", []) if unit_id not in own]
                else:
                    await _retire_lost_credentials(manifest, generation.source, lost, keep=set(own))
            prior = await RetryReceipt.load(generation.source)
            entry = manifest.source_record(generation.source)
            prior_ids = list(entry.get("unit_ids", [])) if entry else []
            if prior is not None:
                prior_ids.extend(prior.unit_ids)
            committed = list(dict.fromkeys([*prior_ids, *generation.unit_ids]))
            live_ids = await live_unit_ids(committed)
            # Units only this attempt recorded on the lost entry are still new.
            recorded = set(own) - set(lost.get("unit_ids", [])) if lost is not None else set()
            created = len((set(generation.unit_ids) - (set(prior_ids) - recorded)).intersection(live_ids))
            if generation.pending and committed and not live_ids:
                # Every committed unit was deleted before this first projection.
                # Retire the pending work, as a deletion after projection does;
                # a generation that committed nothing stays retryable.
                flags.append(RETRY_DISCARDED)
                await retire_generation(manifest, generation, committed)
                if prior is not None:
                    await prior.remove()
                return [], 0
            generation.unit_ids = live_ids
        else:
            created = len(generation.unit_ids)

        saved = False
        if generation.pending:
            if can_retry:
                try:
                    await generation.save()
                    saved = True
                except Exception as exc:
                    logger.warning("Could not save credential retry state (%s)", type(exc).__name__)
            if not saved:
                flags.append(RETRY_UNAVAILABLE)
        # Save held work before its public projection. Reference deletion
        # cannot tombstone that projection before the marker has settled.
        await publish_manifest(
            manifest.add_source, generation.source, source_type=generation.source_type,
            extracted_path=generation.extracted_path, original_path=generation.original_path,
            unit_ids=generation.unit_ids, content_hash=generation.content_hash, ingest_options=generation.options,
            incomplete=bool(generation.pending), retry_generation=generation.generation if managed else None,
            generation_unit_ids=[*own, *carried],
        )
        if saved:
            generation.projected = True
            await generation.save()
        elif prior is not None:
            await prior.remove()
        return generation.unit_ids, created

async def retire_generation(manifest: ManifestManager, generation: RetryReceipt, committed: list[str]) -> None:
    """Tombstone a generation whose committed units are all gone, keeping no pending work."""
    generation.pending, generation.unit_ids = [], committed
    await publish_manifest(manifest.project_retry, generation, [])


async def _retire_lost_credentials(manifest: ManifestManager, source: str, lost: dict, *, keep: set[str]) -> None:
    """Delete credentials a receipt-less generation wrote that re-extraction did not reuse.

    The caller holds the writer, so ownership and the deletes are decided
    together. Only an untrusted credential this source's ingest wrote is
    deleted. A user-edited credential, another writer's credential that the
    ingest deduplicated onto, and anything another source or receipt also
    owns are kept. An unreadable manifest raises before anything is deleted.

    It deletes through the private ``_delete_reference_entry`` because the public
    wrapper takes the same non-reentrant writer lock and would deadlock. That
    also skips the wrapper's cancellation shield, so the caller must settle this
    call against cancellation; the orchestrator does, by running
    ``publish_source_generation`` under ``settle_resource_task``.
    """
    from genesis.db.crud import knowledge
    from genesis.mcp import memory_mcp
    from genesis.memory.reference_ops import _delete_reference_entry

    candidates = [unit_id for unit_id in lost.get("generation_unit_ids", []) if unit_id not in keep]
    if not candidates:
        return
    memory_mcp._require_init()
    db = memory_mcp._db
    elsewhere = manifest.units_owned_elsewhere(source)
    for (receipt,) in await db.execute_fetchall(
        "SELECT receipt FROM knowledge_credential_retries WHERE source_key != ?", (fingerprint(source),),
    ):
        elsewhere.update(json.loads(receipt).get("unit_ids", []))
    for unit_id in candidates:
        if unit_id in elsewhere:
            continue
        rows = await db.execute_fetchall(
            "SELECT k.project_type, k.domain, k.ingestion_source, s.meta FROM knowledge_units k "
            "LEFT JOIN reference_secrets s ON s.id = k.secret_ref WHERE k.id = ?",
            (unit_id,),
        )
        if not rows:
            continue
        project_type, domain, ingested_from, meta = rows[0]
        try:
            provenance = json.loads(meta).get("provenance") if meta else None
        except ValueError:
            provenance = None
        source_doc = provenance.get("source_doc") if isinstance(provenance, dict) else None
        if (
            knowledge.holds_secret(project_type, domain) and source_doc == source
            and ingested_from in (None, source) and knowledge._meta_fields(meta)[1] == knowledge.UNTRUSTED
        ):
            await _delete_reference_entry(db, memory_mcp._store, unit_id)


async def publish_manifest(operation, /, *args, **kwargs):
    from genesis.db.request_database import settle_resource_task

    # The edit can wait for another process. Keep source ownership until
    # the thread settles, including when the caller cancels its request.
    return await settle_resource_task(asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs)))

async def replay_credentials(
    manifest: ManifestManager, store_credential, receipt: RetryReceipt, *, project_type: str, purpose: list[str] | None,
) -> IngestResult:
    from genesis.db.request_database import settle_resource_task
    from genesis.mcp import memory_mcp
    from genesis.memory.provenance import derive_origin_class

    memory_mcp._require_init()
    origin_class = derive_origin_class(source_pipeline="curated", collection="knowledge_base")
    for pending in receipt.pending:
        try:
            # Settle only the admitted write. A cancellation raises here and
            # leaves the later pending items in the receipt for the next request.
            await settle_resource_task(asyncio.create_task(store_credential(
                memory_mcp, pending.unit, project_type=project_type, source=receipt.source, purpose=purpose,
                origin_class=origin_class, retry_ack=RetryAcknowledgement(
                    receipt.source, receipt.generation, pending, manifest,
                ),
            )))
        except Exception as exc:
            logger.warning("A credential replay deferred (%s)", type(exc).__name__)

    try:
        return await settle_resource_task(asyncio.create_task(_finish_credential_retry(manifest, receipt)))
    except Exception as exc:
        logger.warning("Could not project credential retry state (%s)", type(exc).__name__)
        return IngestResult(
            receipt.source, receipt.source_type, 0, quality_flags=[RETRY_UNAVAILABLE],
            error="Credential retry projection is unavailable.",
        )

async def _finish_credential_retry(manifest: ManifestManager, receipt: RetryReceipt) -> IngestResult:

    # Keep the live-ID snapshot and its projection ordered with SQLite deletes.
    path = env.genesis_db_path()
    async with writer(path=path), get_raw_db(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        current = await RetryReceipt.load(receipt.source, db=db)
        if current is None and receipt.is_tombstoned(manifest):
            return IngestResult(receipt.source, receipt.source_type, 0, quality_flags=[RETRY_DISCARDED])
        if current is None or current.generation != receipt.generation:
            raise RuntimeError("Credential retry state changed during replay")
        live_ids = await current.live_unit_ids(db=db)
        tree_doc_id, discarded = await publish_manifest(manifest.project_retry, current, live_ids)
        if discarded or not current.pending:
            await current.remove(db=db)
        elif not current.projected:
            current.projected = True
            await current.save(db=db)
        await db.commit()
    if discarded:
        return IngestResult(receipt.source, current.source_type, 0, quality_flags=[RETRY_DISCARDED])
    new_ids = set(current.created_ids) - set(receipt.created_ids)
    return IngestResult(
        receipt.source, current.source_type, len(new_ids.intersection(live_ids)),
        unit_ids=live_ids, quality_flags=[
            *current.source_flags, *(f"{CREDENTIAL_NOT_STORED}{item.reason}" for item in current.pending),
        ],
        tree_index_doc_id=tree_doc_id,
    )
