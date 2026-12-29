#!/usr/bin/env python3
"""Read-only dry run of the memory alias-text repair.

Plans, with the same planner the repair will use (``genesis.memory.alias_repair``),
every stored text the old alias rule may have rewritten (memory text and
pending embeddings, the stores ``MemoryStore.store`` wrote through it), and
prints what the repair would do:

- rows per store and per source, and rows the S3 guard skips;
- what boot would decide now, from the migration's own read-only ``readiness``
  check: the cutoff and arrival (the stored ones when an earlier attempt saved
  them; computed now otherwise, and never saved), the memory servers that may
  still run the old rule (B3), the memories waiting on a pending embedding not
  yet embedded (PC-13), and whether an earlier attempt left backups;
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

REPO_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import genesis  # noqa: E402
from genesis import env  # noqa: E402
from genesis.db.data_migrations import (  # noqa: E402
    d20261215064530_repair_alias_rewritten_text as repair,
)
from genesis.db.data_migrations._util import MigrationDependencyUnavailable  # noqa: E402
from genesis.memory import (  # noqa: E402
    alias_repair_rows,
    entity_resolution,  # noqa: F401 - tests set the alias file's path on it
)
from genesis.memory.alias_repair import (  # noqa: E402
    Row,
    RowPlan,
    created_before,
    old_rule_could_produce,
    spellings,
)
from genesis.memory.alias_repair_rows import PAYLOAD_KEYS, chunks  # noqa: E402

_BATCH = 256

#: The alias map, read without the loader that writes the seed file.
_aliases = alias_repair_rows.read_alias_map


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
    for batch in chunks(valid, _BATCH):
        resp = http.post(
            f"/collections/{collection}/points",
            json={"ids": batch, "with_payload": PAYLOAD_KEYS, "with_vector": False},
        )
        resp.raise_for_status()
        for point in resp.json()["result"]:
            out[str(point["id"])] = point.get("payload") or {}
    return out


def read_rows(db: sqlite3.Connection, http: httpx.Client, canonicals: list[str]) -> list[Row]:
    """``alias_repair_rows.read_rows``, with payloads read by id over HTTP."""
    return alias_repair_rows.read_rows(
        db, lambda collection, ids: _payloads(http, collection, ids), canonicals
    )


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
    changed = alias_repair_rows.targets(plans)
    table(
        "Rows the repair would change, per store and source",
        Counter(f"{p.row.store} / {_label(p.row.source)}" for p in changed),
    )
    print(
        "\n(An upper bound: at write time the repair skips a copy changed since "
        "planning, a memory with a pending delete, and a point whose payload disagrees.)",
        file=out,
    )
    _readiness(args.ready, out)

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


_READINESS = (
    ("servers", "pre-fix memory servers alive (started before the arrival + 1 s)"),
    ("hidden", "why the process table is incomplete (None: it is complete)"),
    (
        "waiting",
        "Memories the repair waits on (a pending embedding not yet embedded, by memory id, "
        "planned or backed up; never rewritten, repaired once embedded)",
    ),
    ("backed_up", "memories backed up by an earlier attempt"),
)


def _readiness(ready: dict, out) -> None:
    """What boot would decide now, from the migration's own ``readiness`` check."""
    print("\n## What boot would decide now (the migration's readiness check)", file=out)
    for key, label in _READINESS:
        if key in ready:
            print(f"{label}: {ready[key]}", file=out)
    verdict = ready["blocker"] and f"defer ({ready['blocker']})"
    if not verdict:
        verdict = "repair the rows above" if ready["cutoff"] else "complete, nothing repaired"
    print(f"boot would: {verdict}", file=out)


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
    if references is None or source is None or veto is None:
        found = alias_repair_rows.planning_inputs(
            repo, args.aliases, [env.genesis_home(), env.claude_home()]
        )
        references = found[0] if references is None else references
        source = found[1] if source is None else source
        veto = found[2] if veto is None else veto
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
    planned: dict = {}

    def plan(cutoff, reader=lambda collection, ids: _payloads(client, collection, ids)):
        planned["rows"] = rows = alias_repair_rows.read_rows(db, reader, list(spelled))
        planned["plans"] = plans = alias_repair_rows.plan_rows(
            rows,
            aliases=args.aliases,
            cutoff=cutoff,
            references=references,
            source=source,
            veto=veto,
        )
        return {p.row.memory_id or p.row.id for p in plans if p.new != p.row.content}

    try:
        try:
            state = repair._read_state()
            stored = all(repair._stored_time(state, key) for key in ("cutoff", "arrival"))
            args.ready = repair.readiness(db, state, plan, save=False, repo=repo)
            why = args.ready["why"]
        except MigrationDependencyUnavailable as exc:  # the boot defers on it too
            args.ready = {"cutoff": None, "blocker": str(exc)}
            why = f"unreadable now, try again: {exc}"
        args.cutoff = args.ready["cutoff"]
        if args.cutoff is None:
            print(f"fix cutoff: UNKNOWN ({why}); nothing is planned", file=out)
        else:
            print(f"fix cutoff: {args.cutoff.isoformat()} ({why})", file=out)
            print(
                f"fix arrival: {args.ready['arrival'].isoformat()} "
                f"({'stored by an earlier attempt' if stored else 'computed now, not saved'})",
                file=out,
            )
        if "plans" not in planned:  # nothing can be planned: no Qdrant read, which may be down too
            plan(args.cutoff, lambda _c, _ids: {})
    finally:
        db.close()
        if http is None:
            client.close()

    report(planned["rows"], planned["plans"], args, out, table)


def _open_read_only(db_path: Path):
    """``mode=ro``, behind the admission fence (``main`` checks it first as well)."""
    if _db_is_fenced(db_path):
        raise SystemExit(f"{db_path} is fenced ({_FENCED})")
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)


if __name__ == "__main__":
    sys.exit(main())
