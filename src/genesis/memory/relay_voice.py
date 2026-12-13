"""Project one accepted peer voice turn into externally scoped memory."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID, uuid5

from genesis.cc.managed_session import metadata
from genesis.db.crud import memory, pending_embeddings
from genesis.memory.provenance import ORIGIN_EXTERNAL_UNTRUSTED, RELAY_VOICE_SOURCE
from genesis.peers.outbox import registry_for_db
from genesis.peers.protocol import OWNER_LIVE_VOICE, PEER_RECEIPT_TEXT_BYTES
from genesis.security.output_scanner import scan_outbound
from genesis.util.execution_privacy import private_execution

logger = logging.getLogger(__name__)
_PENDING = "source_tag='agent_api' AND relay_voice_projection_state='pending'"


async def project_relay_voice(db) -> dict[str, int]:
    """Drain a bounded batch from durable admissions, independently of agent launch."""
    registry = await registry_for_db(db)
    pending = await db.execute_fetchall(
        f"SELECT id FROM cc_sessions WHERE {_PENDING} ORDER BY started_at, id LIMIT 50"  # noqa: S608
    )
    summary = {"stored": 0, "skipped": 0, "errors": 0}
    for (receipt_id,) in pending:
        try:
            with private_execution():
                async with registry.transaction() as owned:
                    outcome = await _project_receipt(owned, receipt_id)
            if outcome:
                summary[outcome] += 1
        except Exception as exc:
            logger.warning("Relay voice projection failed (%s)", type(exc).__name__)
            summary["errors"] += 1
    return summary


async def _project_receipt(db, receipt_id: str) -> str | None:
    row = await (
        await db.execute(
            f"SELECT metadata FROM cc_sessions WHERE {_PENDING} AND id=?",  # noqa: S608
            (receipt_id,),
        )
    ).fetchone()
    if row is None:
        return None
    meta = metadata(dict(row))
    content = meta.get("peer_prompt")
    peer = meta.get("peer_id")
    if (
        meta.get("voice_provenance") != OWNER_LIVE_VOICE
        or meta.get("owner_relay") is not True
        or not isinstance(content, str)
        or not content.strip()
        or len(content.encode("utf-8")) > PEER_RECEIPT_TEXT_BYTES
    ):
        reason = "invalid_receipt"
    elif not await _relay_still_allowed(db, peer, meta.get("peer_epoch")):
        reason = "grant_unavailable"
    elif not scan_outbound(content).safe:
        reason = "scan_refused"
    else:
        reason = None

    outcome = "skipped"
    if reason is None:
        await _store_observation(db, receipt_id, peer, content)
        outcome = "stored"
    else:
        logger.info("Relay voice projection skipped (%s)", reason)
    await db.execute(
        "UPDATE cc_sessions SET relay_voice_projection_state=? WHERE id=?",
        (outcome, receipt_id),
    )
    return outcome


async def _relay_still_allowed(db, peer: object, epoch: object) -> bool:
    row = await (
        await db.execute(
            """SELECT 1 FROM peers WHERE peer_id=? AND epoch=? AND active=1 AND same_owner=1
               AND (SELECT COUNT(*) FROM peer_grants
                    WHERE peer_id=peers.peer_id AND decision='allow'
                    AND capability IN ('conversation', 'owner_relay'))=2""",
            (peer, epoch),
        )
    ).fetchone()
    return row is not None


async def _store_observation(db, receipt_id: str, peer: str, content: str) -> None:
    memory_id = str(uuid5(UUID(receipt_id), "relayed-live-voice"))
    now = datetime.now(UTC).isoformat()
    tag = f"via:{peer}"
    await memory.upsert(db, memory_id=memory_id, content=content, tags=tag, commit=False)
    await memory.create_metadata(
        db, memory_id=memory_id, created_at=now, embedding_status="pending",
        origin_class=ORIGIN_EXTERNAL_UNTRUSTED, speech_act="observation",
        assertion_provenance="external", relay_voice_receipt_id=receipt_id,
        relay_voice_peer=peer, commit=False,
    )
    await pending_embeddings.create(
        db, id=memory_id, memory_id=memory_id, content=content, memory_type="episodic",
        collection="episodic_memory", created_at=now, tags=tag, source=RELAY_VOICE_SOURCE,
        source_session_id=receipt_id, source_pipeline=RELAY_VOICE_SOURCE, commit=False,
    )
