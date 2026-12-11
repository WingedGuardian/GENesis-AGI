"""Publication and retirement of pre-holdout credential memories."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from genesis.db.connection import get_db
from genesis.db.crud import deferred_work, knowledge, pending_embeddings
from genesis.db.request_database import settle_resource_task
from genesis.knowledge.lifetime import writer
from genesis.memory.delete_tombstones import has_open_tombstone, record_delete_intent

logger = logging.getLogger(__name__)

WORK_TYPE = knowledge.LEGACY_RETIREMENT_WORK_TYPE
_REASON = "legacy credential predecessor"
_VALUE_MARKER = "\n\nValue: "
_LEGACY = "project_type = 'reference' AND domain = 'reference.credentials' AND secret_ref IS NULL"


class LegacyCredentialUnresolved(ValueError):  # noqa: N818 - names the row state
    """The exact old value cannot be decoded without guessing."""


def same_revision(current: dict | None, expected: dict) -> bool:
    return current is not None and all(
        current[field] == expected[field]
        for field in ("id", "project_type", "domain", "concept", "body", "qdrant_id", "secret_ref")
    )


def legacy_fields(row: dict) -> tuple[str, str]:
    """Decode old writer trailers only when the stored metadata identifies them."""
    from genesis.security.card_shapes import contains_card_number

    body = row["body"] or ""
    header = f"[{knowledge.CREDENTIAL_DOMAIN}] {row['concept']}\n\n"
    if not body.startswith(header):
        raise LegacyCredentialUnresolved("legacy credential body does not match its recorded header")
    detail, marker, value = body[len(header):].partition(_VALUE_MARKER)
    if not marker or _VALUE_MARKER in value:
        raise LegacyCredentialUnresolved("ambiguous legacy credential value boundary")
    detail = detail.strip()

    try:
        tags = json.loads(row.get("tags") or "null")
    except ValueError:
        tags = None
    tags_known = isinstance(tags, list) and tags[:2] == ["reference", "credentials"]
    extra = tags[2:] if tags_known else []
    pipeline = row.get("source_pipeline")
    if pipeline == "extraction_job" and extra[-1:] == ["auto_captured"]:
        extra = extra[:-1]
    expected_tags = ", ".join(extra) if extra and all(isinstance(tag, str) for tag in extra) else ""
    trailer = f"\nTags: {expected_tags}" if expected_tags else ""

    value = _strip_legacy_capture(row, value, trailer)
    if trailer:
        if not value.endswith(trailer):
            raise LegacyCredentialUnresolved("legacy credential tags do not match its stored trailer")
        value = value[:-len(trailer)]
    elif not tags_known and "\n" in value and value.rsplit("\n", 1)[1].startswith("Tags: "):
        raise LegacyCredentialUnresolved("ambiguous legacy credential tags trailer")
    if (
        value == knowledge.SECRET_PLACEHOLDER or detail == knowledge.DETAIL_PLACEHOLDER
        or (value and not value.strip())
        or contains_card_number(value) or contains_card_number(detail)
    ):
        raise LegacyCredentialUnresolved("legacy credential contains an unresolved held field")
    return value, detail


def _strip_legacy_capture(row: dict, value: str, tags: str) -> str:
    marker = "\nCaptured: "
    fixed = {
        "extraction_job": "via=extraction_job session=",
        "migrate_reference_data": "via=migrate_reference_data source=",
    }.get(row.get("source_pipeline"))
    via, at = row.get("source_platform"), row.get("source_date")
    metadata = " ".join(
        part for part in (f"via={via}" if via and via != "manual" else "", f"at={at}" if at else "")
        if part
    )
    if tags and value.endswith(tags) and not (fixed or metadata):
        if re.search(re.escape(tags + marker) + r"(?:session|via|at)=", value):
            raise LegacyCredentialUnresolved("ambiguous legacy credential capture trailer")
        return value

    # The old writer could interpolate newlines into the capture fields. Look
    # for the envelope boundary, not the body's last line.
    prefix = tags + marker + (fixed or "")
    matches = re.finditer(re.escape(prefix), value)
    match = next(matches, None)
    if match is not None and next(matches, None) is None:
        captured = value[match.end():]
        if fixed or (
            captured.startswith(("session=", "via=", "at="))
            and (tags or (metadata and (captured == metadata or captured.endswith(" " + metadata))))
        ):
            return value[:match.start()] + tags
    if fixed or metadata or re.search(r"\nCaptured: (?:session|via|at)=", value):
        raise LegacyCredentialUnresolved("ambiguous legacy credential capture trailer")
    return value


def legacy_mask_inputs(name: str, row: dict, value: str, detail: str) -> tuple:
    from genesis.memory.reference_masks import historical_name_tail

    matches = [(value, detail, False)]
    if row.get("source_pipeline") == "extraction_job":
        tail = historical_name_tail(name, value, detail)
        if tail:
            matches.append((tail, None, False))
    return tuple(matches)


async def legacy_unit_ids(db) -> list[str]:
    rows = await db.execute_fetchall(
        f"SELECT id FROM knowledge_units WHERE {_LEGACY} ORDER BY rowid"  # noqa: S608
    )
    return [row[0] for row in rows]


async def remaining(db) -> tuple[int, int]:
    rows = await db.execute_fetchall(
        f"SELECT COUNT(*) FROM knowledge_units WHERE {knowledge.INLINE_CREDENTIAL}"  # noqa: S608
    )
    return rows[0][0], len(await retirement_ids(db))


async def retirement_ids(db) -> list[str]:
    rows = await db.execute_fetchall(
        "SELECT DISTINCT json_extract(payload_json, '$.memory_id') FROM deferred_work_queue "
        "WHERE work_type = ? AND status IN ('pending', 'processing') ORDER BY 1",
        (WORK_TYPE,),
    )
    return [row[0] for row in rows]


async def _fence_predecessor(db, memory_id: str) -> None:
    """Inside the caller's transaction, fence an already-unreferenced memory."""
    if not await has_open_tombstone(db, memory_id=memory_id):
        await record_delete_intent(db, memory_id=memory_id, reason=_REASON)
    await pending_embeddings.delete_by_memory(db, memory_id=memory_id, _commit=False)


async def _record_retirement(db, memory_id: str) -> None:
    now = datetime.now(UTC).isoformat()
    await deferred_work.create(
        db, id=uuid.uuid4().hex, work_type=WORK_TYPE, priority=50,
        payload_json=json.dumps({"topic": memory_id, "category": WORK_TYPE, "memory_id": memory_id}),
        deferred_at=now, deferred_reason=_REASON, created_at=now, _commit=False,
    )
    if not await knowledge.qdrant_point_named_elsewhere(db, memory_id, exclude_id=""):
        await _fence_predecessor(db, memory_id)


@asynccontextmanager
async def _transaction(db):
    """Own the transaction on file-backed databases, including across processes."""
    locations = await db.execute_fetchall("PRAGMA database_list")
    path = next(row[2] for row in locations if row[1] == "main")
    conn = await get_db(path, existing_only=True, reconnect=False) if path else db
    try:
        async with conn.execute("BEGIN IMMEDIATE"):
            pass
        yield conn
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise
    finally:
        if path:
            await conn.close()


async def delete_inline_reference(db, row: dict) -> bool:
    """Retain retirement work when SQLite deletion cannot delete the old memory."""
    async with _transaction(db) as conn:
        current = await knowledge.get(conn, row["id"])
        if current is None:
            return False
        if not same_revision(current, row):
            raise knowledge.CredentialKeyChanged("the inline credential changed during deletion")
        deleted = await knowledge.delete(conn, row["id"], _commit=False)
        await _record_retirement(conn, row["qdrant_id"])
        return deleted


async def publish(db, *, legacy: dict, new_key: str, upsert_kwargs: dict) -> tuple[str, bool]:
    """Publish via the standard upsert under the ingest's knowledge writer lock.

    Open a transaction-owned connection for a live SQLite file. The caller
    retains the file lock through commit or rollback even under cancellation.
    """
    async def transaction() -> tuple[str, bool]:
        async with _transaction(db) as conn:
            async with conn.execute(
                f"UPDATE knowledge_units SET concept = ? WHERE {_LEGACY} "  # noqa: S608
                "AND id = ? AND concept = ? AND body = ? AND qdrant_id IS ?",
                (new_key, legacy["id"], legacy["concept"], legacy["body"], legacy["qdrant_id"]),
            ) as cursor:
                if cursor.rowcount != 1:
                    raise knowledge.CredentialKeyChanged("the legacy credential changed during publication")
            result = await knowledge.upsert(conn, **{**upsert_kwargs, "concept": new_key}, _commit=False)
            old_id = legacy["qdrant_id"]
            if old_id and old_id != upsert_kwargs["qdrant_id"]:
                await _record_retirement(conn, old_id)
            return result

    return await settle_resource_task(asyncio.create_task(transaction()))


async def retire(db, store, memory_id: str) -> bool:
    """Drain a predecessor on the runtime loop under the knowledge writer lock."""
    async def attempt() -> bool:
        if await knowledge.qdrant_point_named_elsewhere(db, memory_id, exclude_id=""):
            return False
        # If it was shared at publication, install the ordinary delete fence
        # now. No other knowledge publisher can attach it while we own writer.
        try:
            await _fence_predecessor(db, memory_id)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        result = await store.delete(memory_id)
        if result.get("deferred"):
            return False
        await deferred_work.complete_open_by_identity(
            db, work_type=WORK_TYPE, topic=memory_id, category=WORK_TYPE,
            signal_type=None, completed_at=datetime.now(UTC).isoformat(),
        )
        return True

    async with writer(db):
        return await settle_resource_task(asyncio.create_task(attempt()))
