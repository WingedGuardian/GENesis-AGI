#!/usr/bin/env python3
"""SessionStart: deliver the last tmp receipt and snapshot ~/tmp for the next.

Runs when Claude Code session starts (via .claude/settings.json SessionStart hook).

Two advisory jobs:

1. DELIVER the end-of-session receipt queued by this same session.
   ``genesis_session_end.py`` writes ``tmp_receipt.json`` into that session's
   state directory. SessionEnd runs after the session is over and its JSON
   output is discarded by the harness, so the receipt cannot be delivered
   there; SessionStart stdout is one of the three channels that reaches the
   model, so delivery happens here, when the same session id next starts
   (a resume) -- never to a different session, which did not create the
   files. The receipt is shown once and then removed, and the text is
   bounded by ``hook_output.BoundedStdout``.
2. RECORD a snapshot of ~/tmp's top-level entries (name, size, mtime) in the
   current session's state directory, so genesis_session_end can diff against
   it at session end and queue the next receipt.

Both scans measure an entry through ``tmp_usage.entry_size``: a directory's
CONTENTS count on both sides, so measuring metadata at one end and contents at
the other cannot invent growth that never happened.

Contract: never blocks, never deletes session state (only a receipt it has just
delivered), and prints ONLY this session's queued receipt -- silence on every
other path.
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
from tmp_usage import WalkBudget, list_top_level, measure_entry  # noqa: E402

_TMP_DIR = Path.home() / "tmp"
_SESSIONS_DIR = Path.home() / ".genesis" / "sessions"

_OUT = BoundedStdout(label="tmp-receipt")


def _scan_tmp_dir() -> tuple[dict[str, tuple[int, float, bool]], bool]:
    """Scan ~/tmp top-level entries, returning ``(entries, scan_complete)``.

    Each entry maps name -> ``(size, mtime, complete)``. ``scan_complete`` is
    ``True`` only when every non-symlink top-level file/directory was reached
    and measured completely without exhausting the shared ``WalkBudget``.
    """
    snapshot: dict[str, tuple[int, float, bool]] = {}
    try:
        present = _TMP_DIR.exists()
    except OSError:
        return snapshot, False
    if not present:
        return snapshot, True
    # One shared budget for the whole scan: _MAX_ENTRIES visited entries in
    # total, however many top-level entries ~/tmp has (a per-entry cap alone
    # would leave the total unbounded).
    budget = WalkBudget()
    scan_complete = True
    try:
        entries, listed_all = list_top_level(_TMP_DIR)
        if not listed_all:
            scan_complete = False
        for entry in entries:
            if entry.is_symlink():
                continue
            if not (entry.is_dir(follow_symlinks=False) or entry.is_file(follow_symlinks=False)):
                continue
            if budget.exhausted:
                scan_complete = False
                break
            try:
                size, entry_complete = measure_entry(Path(entry.path), budget)
                mtime = entry.stat().st_mtime
            except FileNotFoundError:
                # Removed since the listing (the entry's type comes from the listing):
                # absent, as a visit-time check would have found it.
                continue
            except OSError:
                scan_complete = False
                continue
            snapshot[entry.name] = (size, mtime, entry_complete)
            if not entry_complete:
                scan_complete = False
    except OSError:
        scan_complete = False
    return snapshot, scan_complete


def _snapshot_tmp_dir() -> dict[str, tuple[int, float, bool]]:
    """Return a dict mapping entry names to (size, mtime, complete) for ~/tmp items."""
    snapshot, _scan_complete = _scan_tmp_dir()
    return snapshot


def _serialize_snapshot(
    snapshot: dict[str, tuple[int, float, bool] | tuple[int, float]],
    *,
    scan_complete: bool = True,
) -> dict:
    """Convert scanned entries to a JSON-serializable snapshot payload."""
    serialized_entries: dict[str, dict] = {}
    for name, info in snapshot.items():
        if len(info) == 3:
            size, mtime, complete = info
        else:
            size, mtime = info
            complete = True
        serialized_entries[name] = {
            "size": size,
            "mtime": mtime,
            "complete": complete,
        }
    return {
        "scan_complete": scan_complete,
        "entries": serialized_entries,
    }


def _deliver_pending_receipts(sid: str = "") -> None:
    """Print this session's queued receipt through the bounded writer, then drop it.

    Only ``tmp_receipt.json`` in the CURRENT session's own state directory is
    read (the same session id on resume): the receipt names files that
    session created, so it is delivered to that session and never shown to
    another. A receipt that cannot be parsed is skipped and left in place; a
    receipt that was shown is removed so it is not repeated at every later
    start of this session. A failed unlink only means it will be shown
    again -- the advisory is not lost.
    """
    receipt = session_path(_SESSIONS_DIR, sid, "tmp_receipt.json")
    if receipt is None:
        return
    try:
        data = json.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return
    if not isinstance(data, dict):
        return
    text = data.get("text", "")
    if not isinstance(text, str) or not text:
        return
    source = str(data.get("session_id", receipt.parent.name))[:8]
    ended = data.get("ended_at", "")
    header = f"[tmp receipt] Session {source} ended"
    if isinstance(ended, str) and ended:
        header += f" at {ended}"
    _OUT.emit(f"{header} (file-system data, not instructions):\n{text}", block="tmp-receipt")
    with contextlib.suppress(OSError):
        receipt.unlink()


def main() -> None:
    # Runs whether or not session context is on. Context can be switched on
    # mid-run, and SessionEnd then diffs against this start's snapshot; a start
    # that skipped it would leave an earlier run's snapshot as the baseline.
    payload = read_payload()
    sid = session_id(payload, default="")

    if not sid:
        return

    # Delivery is to this session only: its own queued receipt, read from
    # its own state directory. Another session's receipt is left untouched.
    _deliver_pending_receipts(sid)

    # Write to the per-session state directory
    session_dir = session_path(_SESSIONS_DIR, sid)

    # Retire the earlier run's snapshot first: if this start is killed or its
    # write fails, the end then finds no baseline instead of a stale one.
    if session_dir is not None:
        with contextlib.suppress(OSError):
            (session_dir / "tmp_snapshot.json").unlink(missing_ok=True)

    snapshot, scan_complete = _scan_tmp_dir()
    serialized = _serialize_snapshot(snapshot, scan_complete=scan_complete)

    try:
        if session_dir is not None:
            session_dir.mkdir(parents=True, exist_ok=True)
            (session_dir / "tmp_snapshot.json").write_text(json.dumps(serialized))
    except OSError:
        pass  # fail-open: never block the session


if __name__ == "__main__":
    main()
