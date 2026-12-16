"""Read the rows the alias-text repair plans, and plan them: one copy for both callers.

The read-only dry run (``scripts/alias_text_repair_dry_run.py``) and the data
migration that applies the repair must plan the same rows from the same proof, so both read and plan through this
module. Only the transport of the Qdrant payload read differs (the dry run posts
by id over HTTP, the migration asks its Qdrant client), so it is passed in.

Only ``MemoryStore.store`` ran the old rule, so what it wrote is read: memory
text (``memory_fts``, one row per memory, by collection) and pending embeddings
not yet embedded. Observations and knowledge units were stored as written and are
not read (PC-5); a knowledge unit linked to a memory is its proof. Every copy of
one memory is planned from one proof bundle (PC-7). A pending embedding is
planned but never rewritten (PC-13): the recovery worker publishes the text it
read when it fetched the row, so the repair waits for it (``waiting``) and then
repairs the memory's text and point (``targets``).
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path

import yaml

from genesis.memory import entity_resolution
from genesis.memory.alias_repair import (
    ReferenceSet,
    Row,
    RowPlan,
    install_references,
    plan_row,
    read_source_messages,
    repo_source_tokens,
    source_index,
)

#: Payload fields the proof bundle reads from a memory's Qdrant point.
PAYLOAD_KEYS = ["source", "transcript_path", "source_line_range"]
PENDING = "pending_embeddings"
_KU_COLUMNS = ("concept", "body", "relationships", "caveats")

#: ``(collection, memory ids) -> {memory id: payload}`` for points that exist.
PayloadReader = Callable[[str, list[str]], dict[str, dict]]


def read_alias_map() -> dict[str, str]:
    """The alias map as ``load_aliases`` reads it (``aliases`` then ``discovered``),
    read directly: that loader writes the seed file when it is missing, and neither
    caller may write it. A missing file means the seed, parsed in memory; a file
    that cannot be parsed raises."""
    try:
        text = entity_resolution._ALIAS_PATH.read_text()
    except FileNotFoundError:
        text = entity_resolution._SEED_ALIASES
    data = yaml.safe_load(text) or {}
    found: dict[str, str] = {}
    for section in ("aliases", "discovered"):
        if isinstance(part := data.get(section), dict):
            found.update({str(k): str(v) for k, v in part.items()})
    return found


def chunks(items: list[str], size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _range(value) -> tuple[int, int] | None:
    if isinstance(value, str) and "," in value:
        value = value.split(",", 1)
    try:
        return int(value[0]), int(value[1])
    except (TypeError, ValueError, IndexError):
        return None


def by_id(db: sqlite3.Connection, sql: str, ids: list[str]) -> list[tuple]:
    rows: list[tuple] = []
    for batch in chunks(ids, 500):
        rows += db.execute(sql.format(marks=",".join("?" * len(batch))), batch).fetchall()
    return rows


def read_rows(db: sqlite3.Connection, payloads: PayloadReader, canonicals: list[str]) -> list[Row]:
    """Every stored text the old rule rewrote that holds a canonical form, with its
    proof sources; none without a canonical form (no alias rewrites anything)."""
    if not canonicals:
        return []
    where = "(" + " OR ".join("instr({col}, ?) > 0" for _ in canonicals) + ")"

    def hits(sql: str, col: str, also: str = "") -> list[tuple]:
        query = f"{sql} WHERE {also}{where.format(col=col)}"  # noqa: S608 - fixed fragments
        return db.execute(query, canonicals).fetchall()

    memories = hits("SELECT memory_id, content, collection FROM memory_fts", "content")
    queued = hits(
        "SELECT id, memory_id, content FROM pending_embeddings",
        "content",
        "status != 'embedded' AND ",
    )
    ids = sorted({m[0] for m in memories} | {q[1] for q in queued})
    by_collection: dict[str, list[str]] = defaultdict(list)
    for mid, _, collection in memories:
        by_collection[collection].append(mid)
    found: dict[str, dict] = {}
    for collection, cids in by_collection.items():
        found.update(payloads(collection, cids))
    pending: dict[str, tuple] = {}
    for r in by_id(
        db,
        "SELECT memory_id, source, transcript_path, source_line_range, created_at "
        "FROM pending_embeddings WHERE memory_id IN ({marks}) ORDER BY created_at, id",
        ids,
    ):
        pending.setdefault(r[0], r[1:])
    meta = {
        r[0]: r[1:]
        for r in by_id(
            db,
            "SELECT memory_id, source_subsystem, created_at FROM memory_metadata "
            "WHERE memory_id IN ({marks})",
            ids,
        )
    }
    cols = ", ".join(_KU_COLUMNS)
    # every unit linked to a memory: units that disagree leave its tokens ambiguous
    knowledge: dict[str, list[str]] = defaultdict(list)
    for r in by_id(
        db,
        f"SELECT qdrant_id, {cols} FROM knowledge_units WHERE qdrant_id IN ({{marks}})",  # noqa: S608 - fixed fragments
        ids,
    ):
        knowledge[r[0]].append("\n".join(t for t in r[1:] if t))

    def proof(mid: str) -> dict:
        """The one proof bundle every copy of memory ``mid`` is planned from."""
        payload = found.get(mid, {})
        p_source, p_path, p_range, p_created = pending.get(mid, (None, None, None, None))
        subsystem, created_at = meta.get(mid, (None, None))
        return {
            "memory_id": mid,
            "source": payload.get("source") or p_source or subsystem or "unknown",
            "transcript_path": payload.get("transcript_path") or p_path,
            "line_range": _range(payload.get("source_line_range") or p_range),
            "knowledge_text": "\n".join(knowledge[mid]) if mid in knowledge else None,
            "created_at": created_at or p_created,
        }

    rows = [Row(id=mid, store=s, content=c, **proof(mid)) for mid, c, s in memories]
    rows += [Row(id=pid, store=PENDING, content=c, **proof(mid)) for pid, mid, c in queued]
    return rows


def _changed(plans: list[RowPlan]) -> list[RowPlan]:
    return [p for p in plans if p.new != p.row.content]


def targets(plans: list[RowPlan]) -> list[RowPlan]:
    """The copies the repair rewrites: memory text whose plan changes it."""
    return [p for p in _changed(plans) if p.row.store != PENDING]


def waiting(rows: list[Row], plans: list[RowPlan]) -> set[str]:
    """Memories the repair would change that hold a pending embedding not yet
    embedded: it waits until the recovery worker has embedded them (PC-13)."""
    changed = {p.row.memory_id or p.row.id for p in _changed(plans)}
    return {r.memory_id for r in rows if r.store == PENDING and r.memory_id in changed}


def planning_inputs(
    repo: Path, aliases: dict[str, str], homes: Iterable[Path]
) -> tuple[list[str], list[str], list[str]]:
    """The reference set, the source tokens and the veto tokens of ``repo``."""
    return (
        install_references(repo, list(homes)),
        repo_source_tokens(repo, aliases),
        repo_source_tokens(repo, aliases, about_rule=True),
    )


def plan_rows(
    rows: list[Row],
    *,
    aliases: dict[str, str],
    cutoff: datetime | None,
    references: list[str],
    source: list[str],
    veto: list[str],
) -> list[RowPlan]:
    """The plan of every row that holds something to repair (``plan_row``)."""
    refs, source_set, veto_set = ReferenceSet(references), source_index(source), source_index(veto)
    return [
        plan
        for row in rows
        if (
            plan := plan_row(
                row,
                aliases=aliases,
                references=refs,
                read_transcript=read_source_messages,
                source=source_set,
                veto=veto_set,
                cutoff=cutoff,
            )
        )
        is not None
    ]
