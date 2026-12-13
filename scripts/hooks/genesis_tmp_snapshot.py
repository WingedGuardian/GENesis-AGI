#!/usr/bin/env python3
"""SessionStart: deliver the last tmp receipt and snapshot ~/tmp for the next.

Runs when Claude Code session starts (via .claude/settings.json SessionStart hook).

Two advisory jobs:

1. DELIVER the end-of-session receipt queued by a previous session.
   ``genesis_session_end.py`` writes ``tmp_receipt.json`` into that session's
   state directory. SessionEnd runs after the session is over and its JSON
   output is discarded by the harness, so the receipt cannot be delivered
   there; SessionStart stdout is one of the three channels that reaches the
   model, so delivery happens here, at the start of the next session. Each
   receipt is shown once and then removed, and the text is bounded by
   ``hook_output.BoundedStdout``.
2. RECORD a snapshot of ~/tmp's top-level entries (name, size, mtime) in the
   current session's state directory, so genesis_session_end can diff against
   it at session end and queue the next receipt.

Both scans measure an entry through ``tmp_usage.entry_size``: a directory's
CONTENTS count on both sides, so measuring metadata at one end and contents at
the other cannot invent growth that never happened.

Contract: never blocks, never deletes session state (only a receipt it has just
delivered), and prints ONLY the queued receipts -- silence on every other path.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_input import read_payload, session_id, session_path  # noqa: E402
from hook_output import BoundedStdout  # noqa: E402
from tmp_usage import entry_size  # noqa: E402

_TMP_DIR = Path.home() / "tmp"
_SESSIONS_DIR = Path.home() / ".genesis" / "sessions"

#: Most receipts shown in one session start. Each is already capped at 15
#: detail lines; this bounds the case of many sessions ending at once so one
#: backlog cannot flood the next session's context.
_MAX_RECEIPTS = 5

_OUT = BoundedStdout(label="tmp-receipt")


def _snapshot_tmp_dir() -> dict:
    """Return a dict mapping entry names to (size, mtime) for ~/tmp top-level items."""
    snapshot: dict[str, tuple[int, float]] = {}
    if not _TMP_DIR.exists():
        return snapshot
    try:
        for entry in sorted(_TMP_DIR.iterdir()):
            if entry.is_dir() or entry.is_file():
                try:
                    snapshot[entry.name] = (entry_size(entry), entry.stat().st_mtime)
                except OSError:
                    continue
    except OSError:
        pass
    return snapshot


def _serialize_snapshot(snapshot: dict[str, tuple[int, float]]) -> dict:
    """Convert (size, mtime) tuples to a JSON-serializable dict."""
    return {name: {"size": size, "mtime": mtime} for name, (size, mtime) in snapshot.items()}


def _deserialize_snapshot(data: dict) -> dict[str, tuple[int, float]]:
    """Convert JSON-serializable dict back to (size, mtime) tuples."""
    result: dict[str, tuple[int, float]] = {}
    for name, info in data.items():
        size = info.get("size", 0)
        mtime = info.get("mtime", 0.0)
        result[name] = (size, mtime)
    return result


def _pending_receipts() -> list[Path]:
    """Receipt files queued by ended sessions, newest session dir first."""
    try:
        session_dirs = [p for p in _SESSIONS_DIR.iterdir() if p.is_dir()]
    except OSError:
        return []
    found: list[tuple[float, Path]] = []
    for session_dir in session_dirs:
        receipt = session_dir / "tmp_receipt.json"
        try:
            if receipt.is_file():
                found.append((receipt.stat().st_mtime, receipt))
        except OSError:
            continue
    found.sort(key=lambda item: item[0], reverse=True)
    return [receipt for _mtime, receipt in found]


def _deliver_pending_receipts() -> None:
    """Print queued receipts through the bounded writer, then drop each shown one.

    A receipt that cannot be parsed is skipped and left in place; a receipt that
    was shown is removed so it is not repeated at every later session start. A
    failed unlink only means it will be shown again -- the advisory is not lost.
    """
    for receipt in _pending_receipts()[:_MAX_RECEIPTS]:
        try:
            data = json.loads(receipt.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        text = data.get("text", "")
        if not isinstance(text, str) or not text:
            continue
        source = str(data.get("session_id", receipt.parent.name))[:8]
        ended = data.get("ended_at", "")
        header = f"[tmp receipt] Session {source} ended"
        if isinstance(ended, str) and ended:
            header += f" at {ended}"
        _OUT.emit(f"{header}:\n{text}", block="tmp-receipt")
        with contextlib.suppress(OSError):
            receipt.unlink()


def main() -> None:
    payload = read_payload()
    sid = session_id(payload, default="")

    # Delivery does not need a session id: the receipts belong to ended
    # sessions, and a start without one still gets the backlog shown.
    _deliver_pending_receipts()

    if not sid:
        return

    snapshot = _snapshot_tmp_dir()
    serialized = _serialize_snapshot(snapshot)

    # Write to the per-session state directory
    session_dir = session_path(_SESSIONS_DIR, sid)

    try:
        if session_dir is not None:
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "tmp_snapshot.json").write_text(json.dumps(serialized))
    except OSError:
        pass  # fail-open: never block the session


if __name__ == "__main__":
    main()
