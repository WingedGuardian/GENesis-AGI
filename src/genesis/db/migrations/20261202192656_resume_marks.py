"""``resume_marks``: one row per interactive session the /resume done-marker has judged.

It holds the latest verdict for a session (the decision, the veto if one fired,
each judge's and the auditor's answer with its reason and model), the
transcript's size and last-entry timestamp at judging time (the rejudge key: an
unchanged session is not judged again), when it was marked, and when a strip of
its mark was seen. A failed run is never stored, so ``verdict`` has no FAILED
value: a session whose judging failed is judged again next run.

New-Store Gate: no existing store holds a per-session classifier verdict.
``cc_sessions`` is the session lifecycle's own record (keyed by Genesis's id,
written by the lifecycle), and adding an offline judge's verdict columns to it
would give one table two unrelated writers; ``session_charters``/``session_ledger`` hold
what the session agreed, not a verdict about it; ``call_site_last_run`` keeps
one row per call site, not per session. Consistency: rows are keyed by the
Claude Code session id, which is the transcript file name. Retention: the sweep
deletes rows whose transcript no longer exists (``crud.resume_marks.delete_missing``),
so the table is bounded by the transcripts on disk. Backed up with genesis.db.

Additive and idempotent; DDL byte-identical to the ``db/schema/_tables.py``
mirror (schema_both_build_paths). The runner owns the transaction: no commit here.
"""

from __future__ import annotations

import aiosqlite

_TABLE_DDL = """
    CREATE TABLE IF NOT EXISTS resume_marks (
        session_id              TEXT PRIMARY KEY,
        verdict                 TEXT NOT NULL
                                  CHECK (verdict IN (
                                    'MARK','VETO','NOT_DONE','ABSTAIN','REFUTED')),
        reason                  TEXT,
        veto                    TEXT,
        judge_a                 TEXT,
        judge_a_confidence      TEXT,
        judge_a_reason          TEXT,
        judge_a_model           TEXT,
        judge_b                 TEXT,
        judge_b_confidence      TEXT,
        judge_b_reason          TEXT,
        judge_b_model           TEXT,
        audit                   TEXT,
        audit_reason            TEXT,
        audit_model             TEXT,
        size_at_judge           INTEGER NOT NULL,
        last_entry_ts_at_judge  TEXT,
        judged_at               TEXT NOT NULL,
        marked_at               TEXT,
        stripped_seen_at        TEXT
    )
    """


async def up(db: aiosqlite.Connection) -> None:
    await db.execute(_TABLE_DDL)


async def down(db: aiosqlite.Connection) -> None:
    """Destructive (dev/test affordance, not a production rollback path)."""
    await db.execute("DROP TABLE IF EXISTS resume_marks")
