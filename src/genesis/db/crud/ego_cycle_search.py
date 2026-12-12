"""Search the existing Ego journal without returning full output by default."""

from string import ascii_lowercase, ascii_uppercase
from unicodedata import normalize

import aiosqlite

from genesis.db.crud._fts import fetch_fts, fts5_term

_LOWER_ASCII = str.maketrans(ascii_uppercase, ascii_lowercase)


async def search(
    db: aiosqlite.Connection, query: str, *,
    sources: tuple[str, ...], limit: int, since: str | None,
    include_output_text: bool,
) -> list[dict]:
    # Lowercase the ASCII query operators. Leave Unicode case folding to
    # the index tokenizer so a letter such as İ does not split into two terms.
    expression = fts5_term(normalize("NFC", query[:4096]).translate(_LOWER_ASCII))
    if expression is None:
        return []
    rows = await fetch_fts(db, """
        SELECT c.id, c.created_at, c.ego_source, c.model_used,
               substr(c.focus_summary, 1, 4000) AS focus_summary,
               CASE WHEN ? THEN substr(c.output_text, 1, 4000) END AS output_text
        FROM ego_cycle_fts
        JOIN ego_cycle_search_keys k ON k.search_id = ego_cycle_fts.rowid
        JOIN ego_cycles c ON c.id = k.cycle_id
        WHERE ego_cycle_fts MATCH ? AND c.ego_source IN (?, ?)
          AND (? IS NULL OR julianday(c.created_at) >= julianday(?))
        ORDER BY rank, c.created_at DESC, c.id
        LIMIT ?
        """, [include_output_text, expression, sources[0], sources[-1], since, since, limit],
        match_index=1,
    )
    results = [dict(row) for row in rows]
    if not include_output_text:
        for row in results:
            row.pop("output_text")
    return results
