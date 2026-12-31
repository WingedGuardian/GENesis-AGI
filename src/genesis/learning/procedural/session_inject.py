"""SessionStart procedure injection — inject CORE-tier procedures.

Queries the procedure store for CORE-tier procedures — the most-proven,
always-on set. Surfacing v2 narrowed this from CORE/ADVISORY/LIBRARY to CORE-only: blind
session-start injection runs before the session topic is known, so it should
carry only procedures proven enough to apply regardless of topic. Lower tiers
surface contextually instead (the proactive hook on the first message, the
tool advisor on tool use, and explicit recall). Renders as compact markdown
within a 200-word budget.

Called by genesis_session_context.py during the SessionStart hook.
"""

from __future__ import annotations

import logging
from pathlib import Path

import aiosqlite

logger = logging.getLogger(__name__)

# Soft cap on procedures considered for injection. The actual rendered list
# is bounded by `_MAX_WORDS`, not this limit — `_MAX_PROCEDURES` is just the
# SQL LIMIT to keep the query cheap. Set above the seed-procedure count so
# that explicit-teach procedures (lower confidence than seeded ones, e.g.,
# 0.667 from `procedure_store`) still enter the candidate pool and get a
# fair shot at the word budget instead of being silently truncated by a
# tight LIMIT clause.
_MAX_PROCEDURES = 10
_MAX_WORDS = 200


async def load_active_procedures(db_path: str | Path, *, read_only: bool = False) -> str | None:
    """Load CORE-tier procedures for session context injection.

    Returns formatted markdown string, or None if no CORE procedures found.
    Budget: 200 words max.
    """
    # Admission check. This opens aiosqlite DIRECTLY (not through a guarded
    # factory) and runs on EVERY knowledge SessionStart, so before this it
    # opened a QUARANTINED database read-WRITE on every session start —
    # MEASURED. The degrade is the one this function already documents for an
    # unopenable database: return None, inject nothing, self-heal once the
    # database is admissible again.
    from genesis.db.admission import database_is_fenced
    from genesis.env import db_busy_timeout_ms

    if database_is_fenced(db_path):
        logger.debug("Procedure injection skipped: database fenced")
        return None

    try:
        if read_only:
            db = await aiosqlite.connect(Path(db_path).absolute().as_uri() + "?mode=ro", uri=True)
        else:
            db = await aiosqlite.connect(str(db_path))
        db.row_factory = aiosqlite.Row
        await db.execute(f"PRAGMA busy_timeout={db_busy_timeout_ms()}")
    except Exception:
        logger.debug("Could not open DB for procedure injection", exc_info=True)
        return None

    try:
        # CORE-tier only — the always-on, most-proven set. v2 narrowed
        # blind session-start injection from CORE/ADVISORY/LIBRARY to CORE so we
        # don't inject mid-tier procedures of uncertain relevance before the
        # session topic is known. Lower tiers surface contextually elsewhere.
        from genesis.learning.procedural.lesson_shape import LIVE_LESSON_SQL

        # A held lesson (external, unreviewed) never reaches a session.
        # LIVE_LESSON_SQL is a constant, not input.
        rows = await db.execute(
            "SELECT task_type, principle, steps, activation_tier, confidence "  # noqa: S608
            "FROM procedural_memory "
            "WHERE activation_tier = 'CORE' AND deprecated = 0 AND quarantined = 0 "
            f"AND ({LIVE_LESSON_SQL}) "
            "ORDER BY confidence DESC LIMIT ?",
            (_MAX_PROCEDURES,),
        )
        results = await rows.fetchall()

        if not results:
            return None

        lines = []
        word_count = 0
        for row in results:
            entry = f"- **{row['task_type']}** ({row['confidence']:.0%}): {row['principle']}"
            entry_words = len(entry.split())
            if word_count + entry_words > _MAX_WORDS and lines:
                break
            lines.append(entry)
            word_count += entry_words

        return "\n".join(lines) if lines else None
    except Exception:
        logger.debug("Procedure injection query failed", exc_info=True)
        return None
    finally:
        await db.close()
