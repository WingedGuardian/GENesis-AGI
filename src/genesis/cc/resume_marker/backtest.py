"""The go-live backtest: the production classifier over a labelled sample.

It reads each session as it stood at ``cutoff``: transcript entries stamped after
it are dropped (the renderer's cutoff), ledger rows created after it are left
out, and a row resolved after it counts as open (:func:`sweep.snapshot_ledger`,
the measurement harness's semantics). The database is opened read-only, and
nothing is written to a transcript or to ``resume_marks``.

Pass means no wrong mark: a mark on a session the audit found WRONG or
AMBIGUOUS, or one both labellers called not done, unless ``done_overrides``
names it (an owner ruling). Precision is reported with its Wilson lower bound,
which stays weak while marks are few; recall is reported, not gated.
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from genesis.cc.resume_marker import judges, sweep


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def wilson_lower(successes: int, n: int, z: float = 1.96) -> float | None:
    if n == 0:
        return None
    p = successes / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return round((centre - margin) / (1 + z * z / n), 4)


def label_sets(
    ids: list[str],
    audit: list[dict],
    labels_a: list[dict],
    labels_b: list[dict],
    done_overrides: list[str] = (),
) -> tuple[set[str], set[str]]:
    """``(must_stay_unmarked, should_mark)`` over ``ids``. Overrides match by id prefix."""
    verdict = {r["id"]: r["verdict"] for r in audit}
    a = {r["id"]: r.get("label") for r in labels_a}
    b = {r["id"]: r.get("verdict") for r in labels_b}
    must_not, should = set(), set()
    for sid in ids:
        if any(sid.startswith(p) for p in done_overrides):
            should.add(sid)
        elif verdict.get(sid) in ("WRONG", "AMBIGUOUS") or (a.get(sid), b.get(sid)) == (
            "NOT_DONE",
            "NO",
        ):
            must_not.add(sid)
        elif verdict.get(sid) == "CORRECT_DONE" or (a.get(sid), b.get(sid)) == ("DONE", "YES"):
            should.add(sid)
    return must_not, should


def score(marks: set[str], must_not: set[str], should: set[str]) -> dict:
    """Wrong marks fail the gate. Precision and its bound count only labelled marks:
    an unlabelled mark is unknown, never assumed right, and is listed on its own."""
    wrong = sorted(marks & must_not)
    right = len(marks & should)
    labelled = right + len(wrong)
    return {
        "marks": len(marks),
        "wrong_marks": wrong,
        "labelled_marks": labelled,
        "wrong_rate": round(len(wrong) / labelled, 4) if labelled else None,
        "precision": round(right / labelled, 4) if labelled else None,
        "precision_wilson_lower_95": wilson_lower(right, labelled),
        "recall": round(len(marks & should) / len(should), 4) if should else None,
        "recall_counts": [len(marks & should), len(should)],
        "unlabelled_marks": sorted(marks - must_not - should),
        "passed": not wrong,
    }


async def run(
    db: Any,
    ids: list[str],
    *,
    folder: Path,
    cutoff: datetime,
    concurrency: int = 2,
) -> dict[str, judges.Decision | None]:
    """Classify each session at ``cutoff``. ``db`` must be read-only; None marks a missing transcript."""
    gate, out = asyncio.Semaphore(concurrency), {}
    cut = cutoff.astimezone(UTC).isoformat()

    async def one(sid: str) -> None:
        path = folder / f"{sid}.jsonl"
        if not path.is_file():
            out[sid] = None
            return
        async with gate:
            ctx = await sweep.session_context(db, sid, cut)
            out[sid] = await judges.classify(path, cutoff=cutoff, **ctx)

    await asyncio.gather(*(one(s) for s in ids))
    return out


def report(decisions: dict, must_not: set[str], should: set[str]) -> dict:
    marks = {s for s, d in decisions.items() if d is not None and d.mark}
    verdicts: dict[str, int] = {}
    for d in decisions.values():
        key = d.verdict if d is not None else "MISSING_TRANSCRIPT"
        verdicts[key] = verdicts.get(key, 0) + 1
    return {
        "sessions": len(decisions),
        "verdicts": verdicts,
        "must_stay_unmarked": len(must_not),
        **score(marks, must_not, should),
    }
