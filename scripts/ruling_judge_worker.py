#!/usr/bin/env python3
"""Entry point for the detached shadow ruling judge (memory spec 3a-2).

Spawned by the Stop hook (``scripts/structured_answer_capture.py``) at most
once per ``SPAWN_INTERVAL_S`` across the machine:

    python scripts/ruling_judge_worker.py --db-path <genesis.db>

Always exits 0 once its arguments parse: nothing reads a detached process's
exit status. It prints one status line, which the hook sends to
``~/.genesis/session_awareness/ruling_judge_err.log`` with any crash.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", required=True)
    args = parser.parse_args()
    if os.environ.get("GENESIS_CC_SESSION") == "1":
        # Only the owner's own foreground session may start the judge (owner
        # ruling 2026-12-02): a dispatched session never runs it.
        print("ruling_judge: skipped in a dispatched session", file=sys.stderr)
        return

    from genesis.memory.ruling_judge import run_once

    outcome = asyncio.run(run_once(args.db_path))
    print(f"ruling_judge: {json.dumps(outcome, sort_keys=True)}", file=sys.stderr)


if __name__ == "__main__":
    main()
