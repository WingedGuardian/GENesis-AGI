"""CRUD for resume_marks: the /resume done-marker's latest verdict per session.

One row per Claude Code session id. A verdict is stored only when every stage
answered; a failed run is never stored (``FAILED`` is refused here and by the
table's CHECK), so that session is judged again next run. Re-judging a session
overwrites its verdict columns and keeps ``marked_at`` / ``stripped_seen_at``,
which record what was done to the transcript, not what was decided about it.
Retention: :func:`delete_missing`, run by the sweep against the transcripts on disk.
Schema authority: migrations 20261202192656_resume_marks and
20261202200205_resume_marks_judge_keys.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, datetime

import aiosqlite

logger = logging.getLogger(__name__)

STORED_VERDICTS = frozenset({"MARK", "VETO", "NOT_DONE", "ABSTAIN", "REFUTED"})

_VERDICT_COLUMNS = (
    "verdict",
    "reason",
    "veto",
    "judge_a",
    "judge_a_confidence",
    "judge_a_reason",
    "judge_a_model",
    "judge_b",
    "judge_b_confidence",
    "judge_b_reason",
    "judge_b_model",
    "audit",
    "audit_reason",
    "audit_model",
    "size_at_judge",
    "last_entry_ts_at_judge",
    "judged_at",
    "prompt_hash",
    "context_hash",
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def upsert_verdict(
    db: aiosqlite.Connection,
    *,
    session_id: str,
    verdict: str,
    size_at_judge: int,
    last_entry_ts_at_judge: str | None,
    reason: str | None = None,
    veto: str | None = None,
    judge_a: str | None = None,
    judge_a_confidence: str | None = None,
    judge_a_reason: str | None = None,
    judge_a_model: str | None = None,
    judge_b: str | None = None,
    judge_b_confidence: str | None = None,
    judge_b_reason: str | None = None,
    judge_b_model: str | None = None,
    audit: str | None = None,
    audit_reason: str | None = None,
    audit_model: str | None = None,
    judged_at: str | None = None,
    prompt_hash: str | None = None,
    context_hash: str | None = None,
) -> None:
    """Insert or overwrite a session's verdict. Raises ValueError for FAILED or an unknown verdict."""
    if verdict not in STORED_VERDICTS:
        raise ValueError(f"resume_marks stores no {verdict!r} verdict (failures are never cached)")
    values = {
        "verdict": verdict,
        "reason": reason,
        "veto": veto,
        "judge_a": judge_a,
        "judge_a_confidence": judge_a_confidence,
        "judge_a_reason": judge_a_reason,
        "judge_a_model": judge_a_model,
        "judge_b": judge_b,
        "judge_b_confidence": judge_b_confidence,
        "judge_b_reason": judge_b_reason,
        "judge_b_model": judge_b_model,
        "audit": audit,
        "audit_reason": audit_reason,
        "audit_model": audit_model,
        "size_at_judge": size_at_judge,
        "last_entry_ts_at_judge": last_entry_ts_at_judge,
        "judged_at": judged_at or _now(),
        "prompt_hash": prompt_hash,
        "context_hash": context_hash,
    }
    cols = ", ".join(_VERDICT_COLUMNS)
    marks = ", ".join("?" for _ in _VERDICT_COLUMNS)
    updates = ", ".join(f"{c} = excluded.{c}" for c in _VERDICT_COLUMNS)
    await db.execute(
        f"INSERT INTO resume_marks (session_id, {cols}) VALUES (?, {marks}) "
        f"ON CONFLICT(session_id) DO UPDATE SET {updates}",
        (session_id, *(values[c] for c in _VERDICT_COLUMNS)),
    )
    await db.commit()


async def get(db: aiosqlite.Connection, session_id: str) -> dict | None:
    cursor = await db.execute("SELECT * FROM resume_marks WHERE session_id = ?", (session_id,))
    row = await cursor.fetchone()
    if row is None:
        return None
    return dict(zip([c[0] for c in cursor.description], row, strict=True))


async def mark(db: aiosqlite.Connection, session_id: str, *, marked_at: str | None = None) -> bool:
    """Record that the session's transcript was marked. False if it has no MARK verdict.

    A re-mark clears ``stripped_seen_at``: the strip it recorded belonged to the old mark.
    """
    cursor = await db.execute(
        "UPDATE resume_marks SET marked_at = ?, stripped_seen_at = NULL "
        "WHERE session_id = ? AND verdict = 'MARK'",
        (marked_at or _now(), session_id),
    )
    await db.commit()
    return (cursor.rowcount or 0) > 0


async def record_stripped(
    db: aiosqlite.Connection, session_id: str, *, seen_at: str | None = None
) -> bool:
    """Record that a marked session's ✓ is gone. Only the first sighting after a mark counts."""
    cursor = await db.execute(
        "UPDATE resume_marks SET stripped_seen_at = ? "
        "WHERE session_id = ? AND marked_at IS NOT NULL AND stripped_seen_at IS NULL",
        (seen_at or _now(), session_id),
    )
    await db.commit()
    return (cursor.rowcount or 0) > 0


async def delete_missing(db: aiosqlite.Connection, present_ids: Iterable[str]) -> int:
    """Delete rows whose session is not in ``present_ids`` (its transcript is gone). Returns the count.

    An EMPTY ``present_ids`` deletes nothing and returns 0 with a warning: it far more
    likely means the transcript folder could not be read than that every transcript
    was deleted, and wiping the table would throw away every verdict and mark record.
    """
    present = set(present_ids)
    if not present:
        logger.warning("resume_marks.delete_missing: no transcripts listed; refusing to delete")
        return 0
    cursor = await db.execute("SELECT session_id FROM resume_marks")
    gone = [r[0] for r in await cursor.fetchall() if r[0] not in present]
    for i in range(0, len(gone), 500):
        chunk = gone[i : i + 500]
        await db.execute(
            f"DELETE FROM resume_marks WHERE session_id IN ({', '.join('?' for _ in chunk)})",
            chunk,
        )
    await db.commit()
    return len(gone)
