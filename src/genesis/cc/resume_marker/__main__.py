"""``python -m genesis.cc.resume_marker``: the backtest and a one-shot sweep.

backtest --sample F --audit F --labels-a F --labels-b F [--cutoff ISO] [--done ID]...
    The production classifier over the sample at the cutoff (default: the sample
    file's mtime). Read-only on genesis.db; writes no transcript and no verdict.
    Prints the report as JSON; exits 1 when a wrong mark was made.
run [--dry]
    One sweep now, in the configured mode (how the morning job runs it, as a
    child process), or forced to dry mode: verdicts are stored, no transcript
    is written. Prints the summary as JSON; exits 2 when live was refused.

Both make model calls through the classifier's own transport (``judges``); this
module builds none, so session text goes nowhere the production sweep would not send it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path


async def _backtest(args) -> int:
    import aiosqlite

    from genesis.cc.resume_marker import backtest, sweep
    from genesis.env import genesis_db_path

    sample = Path(args.sample)
    ids = [line.strip() for line in sample.read_text().splitlines() if line.strip()]
    if args.cutoff:
        cutoff = datetime.fromisoformat(args.cutoff.replace("Z", "+00:00"))
        cutoff = cutoff if cutoff.tzinfo else cutoff.replace(tzinfo=UTC)
    else:
        cutoff = datetime.fromtimestamp(sample.stat().st_mtime, UTC)
    must_not, should = backtest.label_sets(
        ids,
        backtest.load_jsonl(Path(args.audit)),
        backtest.load_jsonl(Path(args.labels_a)),
        backtest.load_jsonl(Path(args.labels_b)),
        args.done,
    )
    async with aiosqlite.connect(f"file:{genesis_db_path()}?mode=ro", uri=True) as live:
        decisions = await backtest.run(live, ids, folder=sweep.project_folder(), cutoff=cutoff)
    result = {"cutoff": cutoff.isoformat(), **backtest.report(decisions, must_not, should)}
    if args.out:
        with open(args.out, "w") as fh:
            for sid, d in sorted(decisions.items()):
                row = {"id": sid, "verdict": d.verdict if d else None, "reason": d and d.reason}
                fh.write(json.dumps(row) + "\n")
    print(json.dumps(result, indent=1))
    return 0 if result["passed"] else 1


async def _run(*, dry: bool) -> int:
    # The morning job stops a sweep with SIGTERM. Cancelling the task lets the
    # headless runner kill each in-flight judge's process group on the way out.
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)

    import aiosqlite

    from genesis.cc.resume_marker.sweep import run_sweep
    from genesis.db.connection import connect_aiosqlite_rw
    from genesis.env import genesis_db_path

    async with connect_aiosqlite_rw(genesis_db_path(), existing_only=True) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA busy_timeout = 15000")
        summary = await run_sweep(db, mode="dry" if dry else None)
    print(json.dumps(summary, indent=1, default=dict))
    return 2 if summary["status"].startswith("refused") else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m genesis.cc.resume_marker")
    sub = parser.add_subparsers(dest="command", required=True)
    bt = sub.add_parser("backtest", help="the go-live gate, read-only")
    for name in ("--sample", "--audit", "--labels-a", "--labels-b"):
        bt.add_argument(name, required=True)
    bt.add_argument("--cutoff", help="ISO time (default: the sample file's mtime)")
    bt.add_argument("--done", action="append", default=[], help="id prefix ruled DONE")
    bt.add_argument("--out", help="write per-session verdicts as JSON lines")
    rn = sub.add_parser("run", help="one sweep now")
    rn.add_argument("--dry", action="store_true", help="force dry mode")
    args = parser.parse_args(argv)
    if args.command == "backtest":
        return asyncio.run(_backtest(args))
    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")
    return asyncio.run(_run(dry=args.dry))


if __name__ == "__main__":
    sys.exit(main())
