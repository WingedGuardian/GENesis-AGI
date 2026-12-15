#!/usr/bin/env python3
"""Read-only dry run of the memory alias-text repair.

Plans, with the same planner the repair will use (``genesis.memory.alias_repair``),
every stored text the old alias rule may have rewritten (memory text and
pending embeddings, the stores ``MemoryStore.store`` wrote through it), and
prints what the repair would do:

- rows per store and per source, and rows the S3 guard skips;
- tokens restored per original spelling and per proving tier;
- tokens left, by reason;
- the full table of distinct garbled tokens with their restoration and the
  tier that proved it (or why each was left);
- a seeded random sample of before/after examples.

It writes to no store. SQLite is opened with ``mode=ro``, after the admission
fence (a fenced database is not opened); on a WAL database SQLite itself may
create the ``-wal`` and ``-shm`` files a reader needs, and writes no page. The
only Qdrant call is ``POST /collections/<name>/points`` by id, without vectors.
The only other file it writes is ``--table-out``, when given: written owner-only
to a staging file beside it, then linked into place, which never replaces an
existing file; never the database or one of its sidecars.

Usage:
    python scripts/alias_text_repair_dry_run.py [--table-out PATH] [--examples 30] [--seed 0]
"""

from __future__ import annotations

import argparse
import os
import random
import sqlite3
import sys
import tempfile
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
    """The alias map as ``load_aliases`` reads it (``aliases`` then ``discovered``),
    read directly: that loader writes the seed file when it is missing, and a dry
    run writes nothing. A missing file means the seed, parsed in memory."""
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


def _db_is_fenced(db_path: Path) -> bool:
    """The admission fence, fail-closed: a database the quarantine marker names, or
    one whose admission state cannot be established (marker unreadable or
    malformed, the check itself failing), is not opened. It does not detect a
    restore in progress."""
    hooks = str(Path(__file__).resolve().parent / "hooks")
    if hooks not in sys.path:
        sys.path.insert(0, hooks)
    try:
        from db_admission_check import database_is_fenced

        return bool(database_is_fenced(db_path))
    except Exception:
        return True


def _nonnegative(value: str) -> int:
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, not {n}")
    return n


_SIDECARS = ("", "-wal", "-shm", "-journal")
_FENCED = "quarantined, or its admission state cannot be read"


def _claim_table(dest: Path, db_path: Path) -> tuple[int, Path]:
    """An owner-only staging file, created exclusively beside ``dest``, for the table
    ``_publish`` later links at ``dest``. Refused, with ValueError and the reason,
    when ``dest`` already names anything (a link included), or names the database
    or one of its sidecars under any spelling or link."""
    db = db_path.resolve()
    target = dest.resolve()
    for suffix in _SIDECARS:
        sidecar = Path(f"{db}{suffix}")
        same = target == sidecar
        if not same and sidecar.exists() and dest.exists():
            same = os.path.samefile(dest, sidecar)
        if same:
            raise ValueError(f"--table-out {dest} is the database{suffix and ' ' + suffix}")
    if os.path.lexists(dest):
        raise ValueError(f"--table-out {dest} already exists; name a new file")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, staging = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".partial", dir=dest.parent)
    return fd, Path(staging)


def _publish(staging: Path, dest: Path) -> None:
    """``staging`` linked at ``dest``: ``os.link`` fails on any existing name, so a
    file that took ``dest`` during the run is never replaced."""
    try:
        os.link(staging, dest)
    except FileExistsError:
        raise ValueError(f"--table-out {dest} appeared during the run; not replaced") from None
    except OSError as exc:  # parent moved, or no hard links here: report, never retry
        raise ValueError(f"--table-out {dest} could not be published: {exc}") from None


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
    """Every stored text the old rule rewrote that holds a canonical form, with its
    proof sources; none without a canonical form (no alias rewrites anything).

    Only ``MemoryStore.store`` ran the old rule, so the targets are what it wrote:
    memory text (``memory_fts``, one row per memory, by collection) and pending
    embeddings not yet embedded. Observations and knowledge units were stored as
    written and are not targets; a knowledge unit linked to a memory is its proof."""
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
    payloads: dict[str, dict] = {}
    for collection, cids in by_collection.items():
        payloads.update(_payloads(http, collection, cids))
    pending: dict[str, tuple] = {}
    for r in _by_id(
        db,
        "SELECT memory_id, source, transcript_path, source_line_range, created_at "
        "FROM pending_embeddings WHERE memory_id IN ({marks}) ORDER BY created_at, id",
        ids,
    ):
        pending.setdefault(r[0], r[1:])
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
    # every unit linked to a memory: units that disagree leave its tokens ambiguous
    knowledge: dict[str, list[str]] = defaultdict(list)
    for r in _by_id(
        db,
        f"SELECT qdrant_id, {cols} FROM knowledge_units WHERE qdrant_id IN ({{marks}})",  # noqa: S608 - fixed fragments
        ids,
    ):
        knowledge[r[0]].append("\n".join(t for t in r[1:] if t))

    def proof(mid: str) -> dict:
        """The one proof bundle every copy of memory ``mid`` is planned from."""
        payload = payloads.get(mid, {})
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
    rows += [
        Row(id=pid, store="pending_embeddings", content=c, **proof(mid)) for pid, mid, c in queued
    ]
    return rows


def _label(source: str) -> str:
    return source.split(":", 1)[0]  # "session:<id>" counts as "session"


def _context(text: str, start: int, length: int, width: int = 50) -> str:
    snippet = text[max(0, start - width) : start + length + width]
    return snippet.replace("\n", " / ")


def report(rows: list[Row], plans: list[RowPlan], args, out, table_file=None) -> None:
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
    copies = Counter(r.memory_id or r.id for r in rows)
    table(
        "Memories by stored copies holding a canonical form",
        Counter(f"{n} {'copy' if n == 1 else 'copies'}" for n in copies.values()),
    )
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

    by_text: dict[tuple[str, str], set[str]] = defaultdict(set)
    for p in plans:
        by_text[(p.row.memory_id or p.row.id, p.row.content)].add(p.new)
    split = {mid for (mid, _), news in by_text.items() if len(news) > 1}
    print(f"\nMemories whose copies of one text plan differently: {len(split)}", file=out)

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
    if table_file is not None:
        table_file.write(
            "count\tgarbled_token\trestored\ttier_or_reason\n" + "\n".join(lines) + "\n"
        )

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
    parser.add_argument("--examples", type=_nonnegative, default=30)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)

    db_path = Path(args.db).expanduser() if args.db else env.genesis_db_path()
    if _db_is_fenced(db_path):
        print(f"{db_path} is fenced ({_FENCED}); not opened", file=sys.stderr)
        return 3
    table = staging = None
    if args.table_out:
        args.table_out = Path(args.table_out).expanduser()
        try:
            fd, staging = _claim_table(args.table_out, db_path)
            table = os.fdopen(fd, "w")
        except (ValueError, OSError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
    out = out or sys.stdout
    try:
        _plan_and_report(args, db_path, table, http, references, source, veto, repo, out)
        if table is not None:
            table.close()
            try:
                _publish(staging, args.table_out)
            except ValueError as exc:
                print(f"refused: {exc}", file=sys.stderr)
                return 2
            print(f"\nToken table written to {args.table_out}", file=out)
    finally:
        # Only the staging name is ever removed; the requested path is never touched.
        if table is not None:
            table.close()
            staging.unlink(missing_ok=True)
    return 0


def _plan_and_report(args, db_path, table, http, references, source, veto, repo, out) -> None:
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

    db = _open_read_only(db_path)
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
    report(rows, plans, args, out, table)


def _open_read_only(db_path: Path):
    """``mode=ro``, behind the admission fence (``main`` checks it first as well)."""
    if _db_is_fenced(db_path):
        raise SystemExit(f"{db_path} is fenced ({_FENCED})")
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)


if __name__ == "__main__":
    sys.exit(main())
