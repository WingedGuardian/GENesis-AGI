#!/usr/bin/env python3
"""Capture owner answers from PAST transcripts into ruling_candidates (one-off, re-runnable).

Reads every top-level ``*.jsonl`` transcript under each project dir of
``~/.claude/projects`` (sub-agent transcripts live in sub-directories and are not
read), streams each WHOLE file through ``structured_answers.scan_file``, and
prints counts. Writes nothing unless ``--apply`` is given, and refuses
``--apply`` when this install's known secret values cannot be loaded, since the
rows are permanent and would then be filtered by patterns only.

Re-runnable: rows are keyed by (tool_use_id, question index), so a second run
adds only answers that appeared since. Run it again once worktrees created before
the capture hook existed have finished, since their sessions never fire it.

The corpus can be many gigabytes. Launch it under the resource wrapper:
``~/genesis/.venv/bin/python -m genesis.hostmetrics run --name answers-backfill
--ram 1 --cpu 50 -- ~/genesis/.venv/bin/python scripts/backfill_structured_answers.py``.
Writes commit every ``--batch`` rows so the server's writer is never held long.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from pathlib import Path

_SA_PATH = Path(__file__).resolve().parent / "structured_answers.py"
_spec = importlib.util.spec_from_file_location("_backfill_structured_answers_sa", _SA_PATH)
sa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sa)


def _transcripts(root: Path):
    for name in sorted(os.listdir(root)):
        project = root / name
        if project.is_symlink() or not project.is_dir():
            continue
        for path in sorted(project.glob("*.jsonl")):
            if path.is_file() and not path.is_symlink():
                yield path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--projects-root", type=Path, default=Path.home() / ".claude" / "projects")
    ap.add_argument("--db", type=Path, default=Path.home() / "genesis" / "data" / "genesis.db")
    ap.add_argument("--apply", action="store_true", help="write rows (default: count only)")
    ap.add_argument("--batch", type=int, default=200, help="rows per write transaction (at least 1)")
    args = ap.parse_args(argv)
    if args.batch < 1:
        ap.error("--batch must be at least 1")

    redaction = sa.redaction_status()
    if args.apply and redaction != "full":
        print(
            "refused: known secret values did not load; rows would be pattern-filtered only",
            file=sys.stderr,
        )
        return 2

    totals = {"files": 0, "unreadable": 0, "candidates": 0, "written": 0}
    skipped: dict[str, int] = {}
    pending: list[dict] = []

    def flush() -> bool:
        # One transaction per --batch rows at most, however many rows one
        # transcript produced, so the server's writer is never held long.
        while pending:
            chunk = pending[: args.batch]
            written = sa.insert(args.db, chunk, source="backfill", redaction=redaction)
            if written is None:
                pending.clear()
                return False
            del pending[: args.batch]
            totals["written"] += written
        return True

    for path in _transcripts(args.projects_root):
        totals["files"] += 1
        try:
            rows, stats = sa.scan_file(path)
        except OSError:
            totals["unreadable"] += 1
            continue
        for key, value in stats.items():
            if key != "records":
                skipped[key] = skipped.get(key, 0) + value
        totals["candidates"] += len(rows)
        if args.apply:
            pending.extend(rows)
            if len(pending) >= args.batch and not flush():
                print("stopped: database not writable (see stderr)", file=sys.stderr)
                return 1
    if args.apply and pending and not flush():
        print("stopped: database not writable (see stderr)", file=sys.stderr)
        return 1

    mode = "apply" if args.apply else "dry-run"
    print(f"mode: {mode}  redaction: {redaction}")
    for key, value in totals.items():
        print(f"{key}: {value}")
    for key, value in sorted(skipped.items()):
        print(f"skipped {key}: {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
