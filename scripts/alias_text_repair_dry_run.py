#!/usr/bin/env python3
"""Read-only dry run of the memory alias-text repair.

Plans, with the same planner the repair will use (``genesis.memory.alias_repair``),
every stored text the old alias rule may have rewritten, and prints what the
repair would do:

- rows per store and per source, and rows the S3 guard skips;
- tokens restored per original spelling and per proving tier;
- tokens left, by reason;
- the full table of distinct garbled tokens with their restoration and the
  tier that proved it (or why each was left);
- a seeded random sample of before/after examples.

It writes to no store. SQLite is opened with ``mode=ro``; the only Qdrant call
is ``POST /collections/<name>/points`` by id, without vectors. The only file
it writes is ``--table-out``, when given.

Usage:
    python scripts/alias_text_repair_dry_run.py [--table-out PATH] [--examples 30] [--seed 0]
"""

from __future__ import annotations

import argparse
import random
import sqlite3
import sys
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

import httpx
import yaml

REPO_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import genesis  # noqa: E402
from genesis import env  # noqa: E402
from genesis.memory import entity_resolution  # noqa: E402
from genesis.memory.alias_repair import (  # noqa: E402
    ReferenceSet,
    Row,
    RowPlan,
    created_before,
    fix_cutoff,
    install_references,
    old_rule_could_produce,
    plan_row,
    read_source_messages,
    repo_source_tokens,
    source_index,
    spellings,
)

_BATCH = 256
_PAYLOAD_KEYS = ["source", "transcript_path", "source_line_range"]
_KU_COLUMNS = ("concept", "body", "relationships", "caveats")


def _aliases() -> dict[str, str]:
    # load_aliases() writes the seed file when it is missing; a dry run writes nothing.
    if entity_resolution._ALIAS_PATH.exists():
        return entity_resolution.load_aliases()
    return {
        str(k): str(v)
        for k, v in yaml.safe_load(entity_resolution._SEED_ALIASES)["aliases"].items()
    }


def _chunks(items: list[str], size: int = _BATCH):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _payloads(http: httpx.Client, collection: str, ids: list[str]) -> dict[str, dict]:
    """Payload fields of existing points, read by id. Ids Qdrant cannot hold
    (not a UUID) are skipped rather than failing the batch."""
    out: dict[str, dict] = {}
    valid = []
    for mid in ids:
        try:
            uuid.UUID(mid)
            valid.append(mid)
        except ValueError:
            continue
    for batch in _chunks(valid):
        resp = http.post(
            f"/collections/{collection}/points",
            json={"ids": batch, "with_payload": _PAYLOAD_KEYS, "with_vector": False},
        )
        resp.raise_for_status()
        for point in resp.json()["result"]:
            out[str(point["id"])] = point.get("payload") or {}
    return out


def _range(value) -> tuple[int, int] | None:
    if isinstance(value, str) and "," in value:
        value = value.split(",", 1)
    try:
        return int(value[0]), int(value[1])
    except (TypeError, ValueError, IndexError):
        return None


def _by_id(db: sqlite3.Connection, sql: str, ids: list[str]) -> list[tuple]:
    rows: list[tuple] = []
    for batch in _chunks(ids, 500):
        rows += db.execute(sql.format(marks=",".join("?" * len(batch))), batch).fetchall()
    return rows


def read_rows(db: sqlite3.Connection, http: httpx.Client, canonicals: list[str]) -> list[Row]:
    """Every stored text holding a canonical form, with its proof sources."""
    where = "(" + " OR ".join("instr({col}, ?) > 0" for _ in canonicals) + ")"

    def hits(sql: str, col: str, also: str = "") -> list[tuple]:
        query = f"{sql} WHERE {also}{where.format(col=col)}"  # noqa: S608 - fixed fragments
        return db.execute(query, canonicals).fetchall()

    memories = hits("SELECT memory_id, content, collection FROM memory_fts", "content")
    ids = [m[0] for m in memories]
    by_collection: dict[str, list[str]] = defaultdict(list)
    for mid, _, collection in memories:
        by_collection[collection].append(mid)
    payloads: dict[str, dict] = {}
    for collection, cids in by_collection.items():
        payloads.update(_payloads(http, collection, cids))
    pending = {
        r[0]: r[1:]
        for r in _by_id(
            db,
            "SELECT memory_id, source, transcript_path, source_line_range "
            "FROM pending_embeddings WHERE memory_id IN ({marks})",
            ids,
        )
    }
    meta = {
        r[0]: r[1:]
        for r in _by_id(
            db,
            "SELECT memory_id, source_subsystem, created_at FROM memory_metadata "
            "WHERE memory_id IN ({marks})",
            ids,
        )
    }
    cols = ", ".join(_KU_COLUMNS)
    knowledge = {
        r[0]: "\n".join(t for t in r[1:] if t)
        for r in _by_id(
            db,
            f"SELECT qdrant_id, {cols} FROM knowledge_units WHERE qdrant_id IN ({{marks}})",  # noqa: S608 - fixed fragments
            ids,
        )
    }

    rows = []
    for mid, content, collection in memories:
        payload = payloads.get(mid, {})
        p_source, p_path, p_range = pending.get(mid, (None, None, None))
        subsystem, created_at = meta.get(mid, (None, None))
        rows.append(
            Row(
                id=mid,
                store=collection,
                content=content,
                source=payload.get("source") or p_source or subsystem or "unknown",
                transcript_path=payload.get("transcript_path") or p_path,
                line_range=_range(payload.get("source_line_range") or p_range),
                knowledge_text=knowledge.get(mid),
                created_at=created_at,
            )
        )
    for oid, content, source, created_at in hits(
        "SELECT id, content, source, created_at FROM observations", "content"
    ):
        rows.append(Row(oid, "observations", content, source or "unknown", created_at=created_at))
    for pid, content, source, path, line_range, created_at in hits(
        "SELECT id, content, source, transcript_path, source_line_range, created_at "
        "FROM pending_embeddings",
        "content",
        "status != 'embedded' AND ",
    ):
        rows.append(
            Row(
                pid,
                "pending_embeddings",
                content,
                source or "unknown",
                path,
                _range(line_range),
                created_at=created_at,
            )
        )
    for col in _KU_COLUMNS:
        ku_sql = f"SELECT id, {col}, ingested_at FROM knowledge_units"  # noqa: S608 - fixed column names
        for kid, text, created_at in hits(ku_sql, col):
            rows.append(
                Row(kid, f"knowledge_units.{col}", text, "knowledge_unit", created_at=created_at)
            )
    return rows


def _label(source: str) -> str:
    return source.split(":", 1)[0]  # "session:<id>" counts as "session"


def _context(text: str, start: int, length: int, width: int = 50) -> str:
    snippet = text[max(0, start - width) : start + length + width]
    return snippet.replace("\n", " / ")


def report(rows: list[Row], plans: list[RowPlan], args, out) -> None:
    def table(title: str, counts: Counter) -> None:
        print(f"\n## {title}", file=out)
        for key, n in sorted(counts.items(), key=lambda kv: (-kv[1], str(kv[0]))):
            print(f"{n:7d}  {key}", file=out)

    before = [r for r in rows if created_before(r, args.cutoff)]
    scanned = Counter(r.store for r in rows)
    late = Counter(
        r.store for r in rows if args.cutoff is not None and not created_before(r, args.cutoff)
    )
    guarded = Counter(
        r.store for r in before if not old_rule_could_produce(r.content, args.aliases)
    )
    table("Rows holding a canonical form, per store", scanned)
    table("Rows left: written after the fix, or with no readable creation time", late)
    table("Rows skipped by the S3 guard (the old rule could not have produced them)", guarded)
    table("Rows with candidate tokens, per store", Counter(p.row.store for p in plans))
    table(
        "Rows with candidate tokens, per store and source",
        Counter(f"{p.row.store} / {_label(p.row.source)}" for p in plans),
    )
    changed = [p for p in plans if p.new != p.row.content]
    table(
        "Rows the repair would change, per store and source",
        Counter(f"{p.row.store} / {_label(p.row.source)}" for p in changed),
    )

    decisions = [d for p in plans for d in p.decisions]
    restored = [d for d in decisions if d.restored is not None]
    print(
        f"\nCandidate tokens: {len(decisions)}; restored: {len(restored)}; "
        f"left: {len(decisions) - len(restored)}",
        file=out,
    )
    table("Tokens restored per original spelling", Counter("+".join(d.spelling) for d in restored))
    table("Tokens restored per proving tier", Counter(d.tier for d in restored))
    table("Tokens left, by reason", Counter(d.reason for d in decisions if d.restored is None))

    distinct = Counter((d.token, d.restored or "-", d.tier or d.reason) for d in decisions)
    print(
        f"\n## Every distinct garbled token ({len({k[0] for k in distinct})} tokens, "
        f"{len(distinct)} token/decision pairs)",
        file=out,
    )
    print("count\tgarbled_token\trestored\ttier_or_reason", file=out)
    lines = [
        f"{n}\t{tok}\t{new}\t{why}"
        for (tok, new, why), n in sorted(distinct.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    print("\n".join(lines), file=out)
    if args.table_out:
        path = Path(args.table_out).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "count\tgarbled_token\trestored\ttier_or_reason\n" + "\n".join(lines) + "\n"
        )
        print(f"\nToken table written to {path}", file=out)

    rng = random.Random(args.seed)
    sample = rng.sample(changed, min(args.examples, len(changed)))
    print(
        f"\n## {len(sample)} random examples (seed {args.seed}) of {len(changed)} changed rows",
        file=out,
    )
    for plan in sample:
        print(f"\n- {plan.row.store} {plan.row.id} ({_label(plan.row.source)})", file=out)
        shift = 0
        for d in plan.decisions:
            if d.restored is None:
                continue
            print(f"  [{d.tier}] {d.token!r} -> {d.restored!r}", file=out)
            print(f"    before: …{_context(plan.row.content, d.start, len(d.token))}…", file=out)
            print(f"    after:  …{_context(plan.new, d.start + shift, len(d.restored))}…", file=out)
            shift += len(d.restored) - len(d.token)


def main(
    argv: list[str] | None = None,
    *,
    http: httpx.Client | None = None,
    references: list[str] | None = None,
    source: list[str] | None = None,
    veto: list[str] | None = None,
    repo: Path | None = None,
    out=None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", help="database path (default: the install's)")
    parser.add_argument("--qdrant-url", help="Qdrant URL (default: the install's)")
    parser.add_argument("--table-out", help="also write the token table (TSV) here")
    parser.add_argument("--examples", type=int, default=30)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    out = out or sys.stdout

    db_path = Path(args.db).expanduser() if args.db else env.genesis_db_path()
    args.aliases = _aliases()
    spelled = spellings(args.aliases)
    repo = repo or env.repo_root()
    if references is None:
        references = install_references(repo, [env.genesis_home(), env.claude_home()])
    if source is None:
        source = repo_source_tokens(repo, args.aliases)
    if veto is None:
        veto = repo_source_tokens(repo, args.aliases, about_rule=True)
    print(
        f"# Alias-text repair dry run, {datetime.now(UTC).isoformat(timespec='seconds')}", file=out
    )
    print(f"planner: {genesis.__file__}", file=out)
    print(f"database (read-only): {db_path}", file=out)
    print(f"spellings: {spelled}", file=out)
    print(f"reference set: {len(references)} entries", file=out)
    print(f"source tokens: {len(source)} (committed text of {repo})", file=out)
    print(f"veto tokens: {len(veto)} (files that discuss the alias rule)", file=out)

    db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    client = http or httpx.Client(base_url=args.qdrant_url or env.qdrant_url(), timeout=60)
    try:
        args.cutoff, why = fix_cutoff(db, repo)
        if args.cutoff is None:
            print(f"fix cutoff: UNKNOWN ({why}); nothing is planned", file=out)
        else:
            print(f"fix cutoff: {args.cutoff.isoformat()} ({why})", file=out)
        rows = read_rows(db, client, list(spelled))
    finally:
        db.close()
        if http is None:
            client.close()

    refs = ReferenceSet(references)
    source_set = source_index(source)
    plans = [
        plan
        for row in rows
        if (
            plan := plan_row(
                row,
                aliases=args.aliases,
                references=refs,
                read_transcript=read_source_messages,
                source=source_set,
                veto=source_index(veto),
                cutoff=args.cutoff,
            )
        )
        is not None
    ]
    report(rows, plans, args, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
