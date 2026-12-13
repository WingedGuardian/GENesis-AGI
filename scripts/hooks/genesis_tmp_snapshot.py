#!/usr/bin/env python3
"""SessionStart: record a snapshot of ~/tmp for end-of-session receipt.

Runs when Claude Code session starts (via .claude/settings.json SessionStart hook).
Records a snapshot of ~/tmp's top-level entries (name, size, mtime) in the
session's state directory so that genesis_session_end can diff against it at
session end and emit an advisory receipt.

Contract: never prints (SessionStart stdout is injected into the session context —
byte-identical silence on every path), never blocks, never deletes.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hook_input import read_payload, session_id, session_path  # noqa: E402


def _snapshot_tmp_dir() -> dict:
    """Return a dict mapping entry names to (size, mtime) for ~/tmp top-level items."""
    tmp_dir = Path.home() / "tmp"
    snapshot: dict[str, tuple[int, float]] = {}
    if not tmp_dir.exists():
        return snapshot
    try:
        for entry in sorted(tmp_dir.iterdir()):
            if entry.is_dir() or entry.is_file():
                try:
                    size = entry.stat().st_size
                    mtime = entry.stat().st_mtime
                    snapshot[entry.name] = (size, mtime)
                except OSError:
                    continue
    except OSError:
        pass
    return snapshot


def _serialize_snapshot(snapshot: dict[str, tuple[int, float]]) -> dict:
    """Convert (size, mtime) tuples to a JSON-serializable dict."""
    return {name: {"size": size, "mtime": mtime} for name, (size, mtime) in snapshot.items()}


def _deserialize_snapshot(data: dict) -> dict[str, tuple[int, float]]:
    """Convert JSON-serializable dict back to (size, mtype) tuples."""
    result: dict[str, tuple[int, float]] = {}
    for name, info in data.items():
        size = info.get("size", 0)
        mtime = info.get("mtime", 0.0)
        result[name] = (size, mtime)
    return result


def main() -> None:
    payload = read_payload()
    sid = session_id(payload, default="")

    if not sid:
        return

    snapshot = _snapshot_tmp_dir()
    serialized = _serialize_snapshot(snapshot)

    # Write to the per-session state directory
    sessions_dir = Path.home() / ".genesis" / "sessions"
    session_dir = session_path(sessions_dir, sid)

    try:
        if session_dir is not None:
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "tmp_snapshot.json").write_text(json.dumps(serialized))
    except OSError:
        pass  # fail-open: never block the session


if __name__ == "__main__":
    main()
