#!/usr/bin/env python3
"""Undo the alias-text repair (data migration d20261215064530) from its backups.

It restores memory text (``memory_fts``) and Qdrant points only: the repair
never rewrites a pending embedding (it waits until the recovery worker has
embedded it), so there is none to restore. If the embedding recovery worker
publishes a point while this runs, run the script again once it settles: a
re-run restores that point.

Each repair attempt wrote its own append-only backup,
``~/.genesis/backups/alias-text-repair-<ts>-<attempt>.jsonl``: a row per memory
it was about to change, with the old text and, for a memory with a Qdrant point,
the point's old payload ``content`` and old vector. With no file arguments every
backup in that directory is read. Each memory is restored to the EARLIEST state
any of them recorded: its earliest text, and the earliest point state backed up
(a later attempt may have backed up a point its predecessor had already
rewritten). A torn last line (an append that did not finish) is skipped; any
other unreadable line stops the script before it changes anything.

Guarded, and a memory is never split: its text is restored only while it holds a
text one of the attempts wrote, its point only while the point shows such a text
(or still its earliest one), and when either has changed since the repair, both
are left as they are and counted (``left_changed_since``). A point that exists
now although none was backed up (made after the repair) is such a change when
it shows a text the repair wrote, since its old vector is not on record. Qdrant
first (vector and payload content of the existing point; never an upsert), then
SQLite, committed per memory, so no SQLite write lock is held across the next
Qdrant call. Running it twice changes nothing the second time.

It refuses (exit 2) unless the migration's ``data_migrations`` row is
``completed``: before that, the next boot would repair the restored texts again.
``--force`` reverts anyway.

Usage:
    python scripts/revert_alias_text_repair.py [--db PATH] [--dir DIR] [--force] [BACKUP.jsonl ...]
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR / "src") not in sys.path:
    sys.path.insert(0, str(REPO_DIR / "src"))

from genesis.db.data_migrations import (  # noqa: E402
    d20261215064530_repair_alias_rewritten_text as repair,
)


def load(paths: list[Path]) -> dict[str, list[dict]]:
    """Every recorded row per memory, earliest first (by attempt, then file order).
    Reads every file in full first, so a corrupt one stops the script before any write."""
    rows = []
    for path in paths:
        for n, row in enumerate(repair.iter_backup(path)):
            if "applied" not in row:
                rows.append((row["attempt"], row["at"], str(path), n, row))
    rows.sort(key=lambda r: r[:4])
    copies: dict[str, list[dict]] = defaultdict(list)
    for *_, row in rows:
        copies[row["memory_id"]].append(row)
    return copies


def _text_state(db: sqlite3.Connection, mid: str, old: str, written: set[str]) -> str:
    """``restore`` (holds a text the repair wrote), ``done`` (holds the old text,
    or the memory is gone) or ``changed`` (anything else)."""
    texts = [r[0] for r in db.execute("SELECT content FROM memory_fts WHERE memory_id = ?", (mid,))]
    if any(t in written for t in texts):
        return "restore"
    return "done" if all(t == old for t in texts) else "changed"


def _point_state(
    client, mid: str, labelled: str | None, first: dict | None, written: set[str]
) -> tuple[str, str | None]:
    """(``restore`` | ``done`` | ``changed``, the collection holding the point).
    With no point backed up (``first`` None), a point that exists now and shows a
    text the repair wrote is ``changed``: its old vector is not on record."""
    labelled = labelled or "episodic_memory"
    for collection in (labelled, repair._OTHER.get(labelled)):
        if collection is None:
            continue
        got = client.retrieve(
            collection_name=collection, ids=[mid], with_payload=["content"], with_vectors=True
        )
        if got:
            shown = (got[0].payload or {}).get("content")
            if first is None:
                return ("changed" if shown in written else "done"), collection
            if shown == first["payload_content"] and got[0].vector == first["vector"]:
                return "done", collection
            if shown in written or shown == first["payload_content"]:
                return "restore", collection
            return "changed", collection
    return "done", None  # the point is gone


def revert(copies: dict[str, list[dict]], db: sqlite3.Connection, client) -> Counter:
    from qdrant_client.models import PointVectors

    counts: Counter = Counter()
    for mid, recorded in copies.items():
        old, written = recorded[0]["old_text"], {r["new_text"] for r in recorded}
        point = next((r for r in recorded if r.get("vector") is not None), None)
        text = _text_state(db, mid, old, written)
        pstate, collection = _point_state(
            client, mid, recorded[0].get("collection"), point, written
        )
        if "changed" in (text, pstate):
            counts["left_changed_since"] += 1
            continue
        if pstate == "restore":
            client.update_vectors(
                collection_name=collection, points=[PointVectors(id=mid, vector=point["vector"])]
            )
            client.set_payload(
                collection_name=collection,
                payload={"content": point["payload_content"]},
                points=[mid],
            )
            counts["points_restored"] += 1
        if text == "restore":
            marks = ",".join("?" * len(written))
            db.execute(
                f"UPDATE memory_fts SET content = ? WHERE memory_id = ? AND content IN ({marks})",  # noqa: S608 - fixed names
                (old, mid, *sorted(written)),
            )
            db.commit()  # per memory: the write lock is never held across a Qdrant call
            counts["texts_restored"] += 1
        if text == pstate == "done":
            counts["already_restored"] += 1
    return counts


def main(
    argv: list[str] | None = None,
    *,
    db_path: Path | None = None,
    client=None,
    backup_dir: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("backups", nargs="*", type=Path, help="backup files (default: all)")
    parser.add_argument("--db", type=Path, help="database path (default: the install's)")
    parser.add_argument("--dir", type=Path, help="backup directory (default: the install's)")
    parser.add_argument(
        "--force",
        action="store_true",
        help="revert although the migration has not completed (the next boot repairs again)",
    )
    args = parser.parse_args(argv)
    from genesis.env import genesis_db_path

    files = args.backups or repair.backup_files(backup_dir or args.dir or repair._backup_dir())
    if not files:
        print("no alias-text-repair backups found; nothing to revert")
        return 0
    copies = load(files)
    path = db_path or args.db or genesis_db_path()
    if client is None:
        from genesis.qdrant.collections import get_client

        client = get_client()
    from genesis.db.connection import connect_sqlite_rw

    db = connect_sqlite_rw(path, timeout=30.0)
    try:
        row = db.execute(
            "SELECT status FROM data_migrations WHERE id = ?", (repair.MIGRATION_ID,)
        ).fetchone()
        status = row[0] if row else None
        if status != "completed" and not args.force:
            print(
                f"refused: migration {repair.MIGRATION_ID} has not completed (status: "
                f"{status or 'not registered'}); the next boot would repair the restored "
                "texts again. Re-run with --force to revert anyway.",
                file=sys.stderr,
            )
            return 2
        counts = revert(copies, db, client)
    finally:
        db.close()
    print(
        f"files: {len(files)}; copies: {len(copies)}; "
        + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items()))
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
