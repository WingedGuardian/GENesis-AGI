#!/usr/bin/env python3
"""Stop / SessionEnd hook: capture the owner's structured answers into ruling_candidates.

Reads the session transcript named by ``transcript_path`` and hands it to
``structured_answers.scan_file``, which turns each answered ``AskUserQuestion``
on an interactive (``entrypoint == "cli"``) record into one raw candidate row.
Rows are not rulings: no reader of rulings selects from that table.

Stop fires at the end of every turn, so an answer given in a turn is captured
when that turn ends; SessionEnd narrows the gap for a session that ends before
the next Stop. Neither fires for a killed session: the re-runnable backfill
(``scripts/backfill_structured_answers.py``) covers that. Only the transcript's
last ``_MAX_SCAN_BYTES`` are read, the window ``edit_failure_sensor.py``
measured (a cold worst case of about 1.7 s against the 30 s timeout); every row
is keyed by (tool_use_id, question index), so re-reading the window each turn
adds nothing.

After the capture, it starts the detached shadow ruling judge
(``scripts/ruling_judge_worker.py``) at most once per ``SPAWN_INTERVAL_S``
across the machine (``spawn_judge``); ``GENESIS_RULING_JUDGE_DISABLED=1``
stops that.

Skipped in dispatched sessions (``GENESIS_CC_SESSION=1``): no owner answers
there. Writes nothing to stdout (a Stop hook's stdout never reaches the model),
never raises and always exits 0: a capture failure must never stop a turn. A
failure prints one stderr line. ``GENESIS_DB_PATH`` overrides the database path
for tests and verification only.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

_SCAN_EVENTS = ("Stop", "SessionEnd")
_MAX_SCAN_BYTES = 25_000_000
_SA_PATH = Path(__file__).resolve().parent / "structured_answers.py"
_WORKER = Path(__file__).resolve().parent / "ruling_judge_worker.py"
# GENESIS_HOME as genesis.env.genesis_home resolves it, so the stamp and the
# worker's lock agree on a relocated install (this hook stays stdlib-only).
_SA_DIR = (
    Path(os.environ.get("GENESIS_HOME") or Path.home() / ".genesis").expanduser()
    / "session_awareness"
)
_JUDGE_STAMP = _SA_DIR / "ruling_judge.stamp"
_JUDGE_ERR_LOG = _SA_DIR / "ruling_judge_err.log"
#: The judge runs at most this often across all sessions: about 28 runs on a
#: typical day (27.6 active 15-minute windows a day, measured over 7 days).
SPAWN_INTERVAL_S = 15 * 60


def _db_path() -> Path:
    return Path(
        os.environ.get("GENESIS_DB_PATH", "") or Path.home() / "genesis" / "data" / "genesis.db"
    ).expanduser()


def _structured_answers():
    spec = importlib.util.spec_from_file_location("_structured_answer_capture_sa", _SA_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(str(_SA_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def capture(data: dict) -> int | None:
    """Rows newly written for this payload's transcript; None when nothing was attempted or it failed."""
    if not isinstance(data, dict) or data.get("hook_event_name") not in _SCAN_EVENTS:
        return None
    transcript = data.get("transcript_path")
    if not isinstance(transcript, str) or not transcript:
        return None
    path = Path(transcript).expanduser()
    if not path.is_file():
        return None
    sa = _structured_answers()
    session = data.get("session_id") if isinstance(data.get("session_id"), str) else None
    rows, stats = sa.scan_file(path, max_bytes=_MAX_SCAN_BYTES, session_hint=session)
    if stats.get("no_answers"):
        # A result with questions but no answers: a declined question, or a
        # changed transcript shape that would otherwise capture nothing silently.
        print(
            f"structured_answer_capture: {stats['no_answers']} question result(s) carried no answers",
            file=sys.stderr,
        )
    if not rows:
        return 0
    return sa.insert(_db_path(), rows, source="hook", redaction=sa.redaction_status())


def spawn_judge(now: float | None = None) -> bool:
    """Start the detached shadow ruling judge at most once per ``SPAWN_INTERVAL_S``.

    The stamp is machine-wide, so many live sessions do not each start one; the
    worker's own lock covers two that pass the stamp together. Costs this hook
    one stat and, at most every interval, one Popen. Never raises.
    """
    if os.environ.get("GENESIS_RULING_JUDGE_DISABLED") == "1":
        return False
    try:
        now = time.time() if now is None else now
        with contextlib.suppress(FileNotFoundError):
            # A stamp from the future (clock skew) counts as expired, never as fresh.
            if 0 <= now - _JUDGE_STAMP.stat().st_mtime < SPAWN_INTERVAL_S:
                return False
        _JUDGE_STAMP.parent.mkdir(parents=True, exist_ok=True)
        _JUDGE_STAMP.touch()
        os.utime(_JUDGE_STAMP, (now, now))
        with _JUDGE_ERR_LOG.open("ab") as err:
            subprocess.Popen(  # noqa: S603 - fixed argv, this interpreter
                [sys.executable, str(_WORKER), "--db-path", str(_db_path())],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err,
            )
        return True
    except Exception as exc:  # noqa: BLE001 - never stop a turn over the judge
        print(
            f"structured_answer_capture: judge not started ({type(exc).__name__})", file=sys.stderr
        )
        return False


def main() -> int:
    if os.environ.get("GENESIS_CC_SESSION") == "1":
        return 0
    try:
        raw = sys.stdin.read()
        if raw.strip():
            capture(json.loads(raw))
    except Exception as exc:  # never stop a turn over a capture failure
        print(f"structured_answer_capture: skipped ({type(exc).__name__}: {exc})", file=sys.stderr)
    spawn_judge()
    return 0


if __name__ == "__main__":
    sys.exit(main())
