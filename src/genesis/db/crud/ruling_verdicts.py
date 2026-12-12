"""CRUD operations for ruling_verdicts, the shadow ruling judge's store.

The only writer is ``genesis.memory.ruling_judge``. Candidates come from
``ruling_candidates`` (structured answers); a verdict is keyed by
(source_kind, source_id).
"""

from __future__ import annotations

from typing import Any

import aiosqlite

_FROM = """
SELECT c.*, v.judge_version AS v_version, v.status AS v_status, v.stage_jev, v.stage_haiku,
       v.attempts, v.jev_kind, v.kind_probs_json, v.kind_confidence, v.session_only,
       v.restatement, v.jev_model, v.haiku_model, v.scrub_stamp
FROM ruling_candidates c
LEFT JOIN ruling_verdicts v ON v.source_kind = 'structured' AND v.source_id = c.id
"""
#: Items a stage still owes, least recently tried first.
_SELECT_RETRY = (
    _FROM
    + """
WHERE v.status = 'incomplete' AND v.judge_version = :version
ORDER BY v.judged_at ASC
LIMIT :limit
"""
)
#: Never judged, judged under another version, or withheld under another scrubber.
_SELECT_NEW = (
    _FROM
    + """
WHERE v.source_id IS NULL
   OR v.judge_version != :version
   OR (v.status = 'skipped_secret' AND COALESCE(v.scrub_stamp, '') != :stamp)
ORDER BY c.source = 'hook' DESC, COALESCE(c.asked_at, c.captured_at) DESC
LIMIT :limit
"""
)

_COLUMNS = (
    "source_kind", "source_id", "judge_version", "source_hash", "scrub_stamp", "status",
    "stage_jev", "stage_haiku", "jev_kind", "kind_probs_json", "kind_confidence",
    "session_only", "restatement", "jev_model", "haiku_model", "attempts", "judged_at",
)  # fmt: skip
_UPSERT = (
    f"INSERT INTO ruling_verdicts ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join(':' + c for c in _COLUMNS)}) "
    "ON CONFLICT (source_kind, source_id) DO UPDATE SET "
    + ", ".join(f"{c} = excluded.{c}" for c in _COLUMNS[2:])
)


async def prepare(db: aiosqlite.Connection) -> bool:
    """Set up a worker connection; True when both tables exist (the server creates them)."""
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA busy_timeout=5000")
    row = await (
        await db.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
            " AND name IN ('ruling_candidates', 'ruling_verdicts')"
        )
    ).fetchone()
    return row[0] == 2


async def select_due(
    db: aiosqlite.Connection, *, version: str, stamp: str, retry_limit: int, batch_limit: int
) -> list[dict]:
    """Up to ``retry_limit`` unfinished items, then new work, ``batch_limit`` in all."""
    params = {"version": version, "stamp": stamp}
    retry = await (await db.execute(_SELECT_RETRY, {**params, "limit": retry_limit})).fetchall()
    new = await (
        await db.execute(_SELECT_NEW, {**params, "limit": max(0, batch_limit - len(retry))})
    ).fetchall()
    return [dict(r) for r in [*retry, *new]]


async def upsert(db: aiosqlite.Connection, verdict: dict[str, Any]) -> None:
    """Insert or replace one verdict; every column in ``_COLUMNS`` must be given."""
    await db.execute(_UPSERT, {c: verdict[c] for c in _COLUMNS})
