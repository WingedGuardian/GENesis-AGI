"""Freeze a continuous digest before delivery and bind replies to that snapshot."""

import json
from dataclasses import dataclass, field

import aiosqlite

_ELIGIBLE_PROPOSALS = """
    FROM ego_proposals p
    JOIN ego_cycles c ON c.id = p.cycle_id
    JOIN ego_continuous_windows w ON w.id = c.window_id AND w.ego_source = p.ego_source
    WHERE p.status = 'pending' AND p.window_digest_revision = p.revision_num
"""

_AVAILABLE_PROPOSALS = f"""
    {_ELIGIBLE_PROPOSALS}
      AND NOT EXISTS (
          SELECT 1 FROM ego_window_digests d, json_each(d.proposal_revisions) item
          WHERE d.window_id = c.window_id AND json_extract(item.value, '$[0]') = p.id
            AND json_extract(item.value, '$[1]') = p.revision_num
      )
"""

_STALE_RESERVATION = f"""
    EXISTS (
        SELECT 1 FROM json_each(digest.proposal_revisions) item
        WHERE NOT EXISTS (
            SELECT 1 {_ELIGIBLE_PROPOSALS}
            AND c.window_id = digest.window_id
            AND p.id = json_extract(item.value, '$[0]')
            AND p.revision_num = json_extract(item.value, '$[1]')
        )
    )
"""


@dataclass(frozen=True)
class FrozenWindowDigest:
    id: str
    window_id: str
    body: str
    proposal_revisions: tuple[tuple[str, int], ...]
    created_at: str
    last_attempt_at: str | None = field(default=None, compare=False)
    delivery_count: int = field(default=0, compare=False)


@dataclass(frozen=True)
class WindowDigestReceipt:
    digest_id: str
    chat_id: int
    delivery_id: str


async def list_candidates(db: aiosqlite.Connection, window_id: str) -> list[dict]:
    cursor = await db.execute(
        f"SELECT p.* {_AVAILABLE_PROPOSALS} AND c.window_id = ? ORDER BY p.created_at, p.id", (window_id,),
    )
    return [dict(row) for row in await cursor.fetchall()]


async def list_ended_windows_with_delivery_work(db: aiosqlite.Connection, ego_source: str) -> list[str]:
    cursor = await db.execute(
        f"""SELECT ended.id FROM ego_continuous_windows ended
            WHERE ended.ego_source = ? AND ended.ended_at IS NOT NULL AND (
                EXISTS (SELECT 1 FROM ego_window_digests d WHERE d.window_id = ended.id AND d.delivered_at IS NULL)
                OR EXISTS (SELECT 1 {_AVAILABLE_PROPOSALS} AND c.window_id = ended.id)
            )
            ORDER BY COALESCE(
                (SELECT max(d.last_attempt_at) FROM ego_window_digests d WHERE d.window_id = ended.id), ended.ended_at
            ), ended.id LIMIT 20""",
        (ego_source,),
    )
    return [row[0] for row in await cursor.fetchall()]


async def freeze(db: aiosqlite.Connection, digest: FrozenWindowDigest) -> bool:
    """Persist once, provided every rendered proposal still matches its revision."""
    revisions = digest.proposal_revisions
    if not revisions or len({proposal_id for proposal_id, _ in revisions}) != len(revisions):
        raise ValueError("a window digest needs unique ordered proposal revisions")
    if any(type(revision) is not int or revision < 1 for _, revision in revisions):
        raise ValueError("a window digest needs positive integer revisions")
    snapshot = json.dumps(revisions)
    cursor = await db.execute(
        f"""INSERT INTO ego_window_digests(id, window_id, body, proposal_revisions, created_at)
            SELECT ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM json_each(?) item
                WHERE NOT EXISTS (
                    SELECT 1 {_AVAILABLE_PROPOSALS}
                      AND c.window_id = ? AND p.id = json_extract(item.value, '$[0]')
                      AND p.revision_num = json_extract(item.value, '$[1]')
                )
            )
            ON CONFLICT(window_id) WHERE delivered_at IS NULL DO NOTHING""",
        (digest.id, digest.window_id, digest.body, snapshot, digest.created_at,
         snapshot, digest.window_id),
    )
    await db.commit()
    return cursor.rowcount == 1


def _from_row(row: aiosqlite.Row) -> FrozenWindowDigest:
    revisions = tuple(tuple(pair) for pair in json.loads(row["proposal_revisions"]))
    receipts = json.loads(row["delivery_ids"] or "null")
    return FrozenWindowDigest(
        row["id"], row["window_id"], row["body"], revisions, row["created_at"], row["last_attempt_at"],
        len(receipts) if isinstance(receipts, list) else 0,
    )


async def get_undelivered(db: aiosqlite.Connection, window_id: str) -> FrozenWindowDigest | None:
    cursor = await db.execute(
        "SELECT * FROM ego_window_digests WHERE window_id = ? AND delivered_at IS NULL", (window_id,),
    )
    row = await cursor.fetchone()
    return _from_row(row) if row is not None else None


async def discard_unattempted(db: aiosqlite.Connection, digest_id: str, *, final: bool) -> bool:
    """Release stale unsent reservations, or include all drafts in the final snapshot."""
    cursor = await db.execute(
        f"""DELETE FROM ego_window_digests AS digest
            WHERE id = ? AND delivered_at IS NULL AND last_attempt_at IS NULL
              AND (? OR {_STALE_RESERVATION})""",
        (digest_id, final),
    )
    await db.commit()
    return cursor.rowcount == 1


async def record_delivery(
    db: aiosqlite.Connection, digest_id: str, delivery_ids: tuple[str, ...], *, chat_id: int, delivered_at: str,
) -> bool:
    """Commit the receipt and every exact reply pointer together."""
    if (
        type(chat_id) is not int or not chat_id or not delivery_ids or len(set(delivery_ids)) != len(delivery_ids)
        or any(not receipt.isascii() or not receipt.isdecimal() or not receipt.strip("0") for receipt in delivery_ids)
    ):
        raise ValueError("a window digest needs unique delivery receipts")
    cursor = await db.execute(
        """UPDATE ego_window_digests SET delivered_at = ?, delivery_chat_id = ?, delivery_ids = ?
           WHERE id = ? AND delivered_at IS NULL""",
        (delivered_at, chat_id, json.dumps(delivery_ids), digest_id),
    )
    await db.commit()
    return cursor.rowcount == 1


async def claim_delivery_attempt(
    db: aiosqlite.Connection, digest: FrozenWindowDigest, *, now: str, final: bool,
) -> bool:
    """Apply the 15-minute limit or reserve the single fresh final attempt."""
    cursor = await db.execute(
        f"""UPDATE ego_window_digests AS digest
           SET final_attempt = CASE
                    WHEN :final AND last_attempt_at IS NULL THEN 1 ELSE final_attempt END,
               last_attempt_at = :attempted_at
           WHERE id = :digest_id AND window_id = :window_id AND delivered_at IS NULL
             AND (last_attempt_at IS NOT NULL OR NOT {_STALE_RESERVATION})
             AND (
               (:final AND (last_attempt_at IS NOT NULL OR NOT EXISTS (
                   SELECT 1 FROM ego_window_digests prior
                   WHERE prior.window_id = :window_id AND prior.final_attempt = 1
               ))) OR (NOT :final AND NOT EXISTS (
                   SELECT 1 FROM ego_window_digests prior
                   WHERE prior.window_id = :window_id
                     AND julianday(prior.last_attempt_at) > julianday(:attempted_at, '-15 minutes')
               ))
           )""",
        {"attempted_at": now, "digest_id": digest.id, "window_id": digest.window_id, "final": final},
    )
    await db.commit()
    return cursor.rowcount == 1


async def get_by_delivery(
    db: aiosqlite.Connection, chat_id: int, delivery_id: str,
) -> FrozenWindowDigest | None:
    cursor = await db.execute(
        """SELECT d.* FROM ego_window_digests d
           JOIN ego_window_digest_deliveries r ON r.digest_id = d.id
           WHERE r.chat_id = ? AND r.delivery_id = ?""",
        (chat_id, delivery_id),
    )
    row = await cursor.fetchone()
    return _from_row(row) if row is not None else None


async def is_window_batch(db: aiosqlite.Connection, batch_id: str) -> bool:
    cursor = await db.execute(
        """SELECT 1 FROM ego_proposals p JOIN ego_cycles c ON c.id = p.cycle_id
           WHERE p.batch_id = ? AND c.window_id IS NOT NULL LIMIT 1""",
        (batch_id,),
    )
    return await cursor.fetchone() is not None


async def has_delivered_revision(db: aiosqlite.Connection, proposal_id: str, revision: int) -> bool:
    cursor = await db.execute(
        """SELECT 1 FROM ego_proposals p
           JOIN ego_cycles c ON c.id = p.cycle_id
           JOIN ego_window_digests d ON d.window_id = c.window_id,
           json_each(d.proposal_revisions) item
           WHERE p.id = ? AND d.delivered_at IS NOT NULL
             AND json_extract(item.value, '$[0]') = p.id
             AND json_extract(item.value, '$[1]') = ?
           LIMIT 1""",
        (proposal_id, revision),
    )
    return await cursor.fetchone() is not None
