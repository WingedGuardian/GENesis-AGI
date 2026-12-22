#!/usr/bin/env python3
"""SessionEnd hook: persist session state for temporal awareness + auto-bookmarks.

Runs when a CC session terminates (via .claude/settings.json SessionEnd hook).
Must complete within 1.5s — file I/O only, no DB queries, no LLM calls.

Writes:
- ~/.genesis/last_foreground_session.json — previous session metadata for
  the next SessionStart to inject temporal context
- ~/.genesis/pending_bookmark.json — session context for auto-bookmark
  creation on next session start

Reads hook input from stdin as JSON:
  {"session_id": "...", "transcript_path": "...", "reason": "...", ...}

The end-of-session receipt (diffing ~/tmp against the snapshot recorded at
SessionStart) runs for EVERY session, background included. It is QUEUED, not
printed: Claude Code discards a SessionEnd hook's JSON output, so the receipt is
written to the session's state directory and delivered when that same session
next starts (``hooks/genesis_tmp_snapshot.py``), which is a channel that
reaches the model. The metadata writes below still skip background sessions
(GENESIS_CC_SESSION=1).
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

# The shared hook-input helper lives in scripts/hooks/; this script runs from
# scripts/ (a different sys.path[0]), so add the hooks dir before importing it.
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
from hook_input import session_path  # noqa: E402
from tmp_usage import WalkBudget, list_top_level, measure_entry  # noqa: E402

_FLAG = Path.home() / ".genesis" / "cc_context_enabled"
_GENESIS_DIR = Path.home() / ".genesis"
_TMP_DIR = Path.home() / "tmp"
_LAST_SESSION_FILE = _GENESIS_DIR / "last_foreground_session.json"
_PENDING_BOOKMARK_FILE = _GENESIS_DIR / "pending_bookmark.json"
# Duplicated from genesis.db.crud.cognitive_state — keep in sync.
# Cannot import from genesis here (file-I/O-only hook, no package deps).
_PATCHES_FILE = _GENESIS_DIR / "session_patches.json"
_MAX_PATCHES = 20

_FILLER_WORDS = frozenset({
    "yes", "no", "ok", "okay", "thanks", "thank you", "sure", "yep",
    "yeah", "nah", "nope", "got it", "sounds good", "looks good",
    "lgtm", "commit that", "do it", "go ahead",
})

_RECEIPT_TOTAL_LINE = "Total: {total} MB"
_RECEIPT_CAP = 15
_GROWTH_THRESHOLD = 100  # MB


def _extract_topic(messages: list[dict], fallback: str = "") -> str:
    """Extract the best topic hint from a message buffer.

    Prefers the first substantive user message (>20 chars, not filler)
    over the last message. Falls back to the provided fallback string.
    """
    for msg in messages:
        text = msg.get("text", "").strip()
        if len(text) > 20 and text.lower() not in _FILLER_WORDS:
            return text[:200]
    return fallback[:200]


def _append_session_patch(
    *,
    patches_file: Path | None = None,
    session_id: str,
    topic_hint: str,
    message_count: int,
    ended_at: str,
) -> None:
    """Append a session patch to the patches file. File-I/O only."""
    path = patches_file or _PATCHES_FILE
    existing: list[dict] = []
    if path.exists():
        try:
            data = json.loads(path.read_text())
            if isinstance(data, list):
                existing = data
        except (json.JSONDecodeError, OSError):
            existing = []  # Corrupt file — start fresh

    # Deduplicate: if this session_id already has a patch, replace it
    existing = [p for p in existing if p.get("session_id") != session_id]

    existing.append({
        "session_id": session_id,
        "ended_at": ended_at,
        "topic": topic_hint,
        "message_count": message_count,
    })

    # Cap at _MAX_PATCHES (keep most recent)
    if len(existing) > _MAX_PATCHES:
        existing = existing[-_MAX_PATCHES:]

    try:
        path.write_text(json.dumps(existing))
    except OSError as exc:
        _warn(f"SessionEnd hook: failed to write session patch: {exc}")


def _warn(message: str) -> None:
    """A note on stderr that can never raise: every caller is already a failure
    path, and a closed or broken stderr must not turn it into an abort."""
    try:
        print(message, file=sys.stderr)
    except (OSError, ValueError):
        # Retire the broken stream, or its unflushed buffer fails again at
        # interpreter shutdown and the hook exits nonzero anyway. Later notes
        # in this run are knowingly dropped: stderr here reaches only the CC
        # debug log, and the receipt failure is also in session_end.log.
        with contextlib.suppress(OSError):
            sys.stderr = open(os.devnull, "w")  # noqa: SIM115


def _tmp_dir_present() -> bool:
    """``~/tmp`` exists; an error reading it counts as absent (nothing to diff)."""
    try:
        return _TMP_DIR.exists()
    except OSError:
        return False


def main() -> None:
    try:
        if not _FLAG.exists():
            return
    except OSError:
        return  # an unreadable flag must not fail the hook

    # Parse hook input from stdin. The receipt runs for every session, so it
    # must happen before the background-session return below.
    try:
        raw = sys.stdin.read()
        hook_input = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, OSError):
        hook_input = {}

    session_id = hook_input.get("session_id", "")
    transcript_path = hook_input.get("transcript_path", "")
    reason = hook_input.get("reason", "other")

    if not session_id:
        return

    now = datetime.now(UTC).isoformat()

    # 0. End-of-session receipt: diff ~/tmp against the snapshot recorded at
    #    SessionStart, listing new entries and entries that grew by at least
    # 100 MB, largest first, capped at 15 lines, with the total. Queued for
    #    delivery when this same session next starts; runs in background
    #    sessions too (#2651: the advisory must behave the same there).
    #    Advisory: an unexpected error here must not skip the end-of-session
    #    writes that follow.
    try:
        _emit_end_of_session_receipt(session_id, now)
    except Exception as exc:  # noqa: BLE001 — advisory receipt, never fatal
        _warn(f"SessionEnd hook: tmp receipt skipped: {exc!r}")
        # stderr from a SessionEnd hook reaches only the CC debug log, so the failure
        # is also kept where a later look can find it.
        with contextlib.suppress(OSError):
            log_dir = _GENESIS_DIR / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(
                log_dir / "session_end.log", "a", encoding="utf-8", errors="backslashreplace"
            ) as fh:
                fh.write(f"{now} tmp receipt skipped for {session_id!r}: {exc!r}\n")

    # Skip Genesis-dispatched background sessions for the metadata writes below.
    if os.environ.get("GENESIS_CC_SESSION") == "1":
        return

    # Read message buffer from session-scoped state (written by UserPromptSubmit).
    # The id is a PATH COMPONENT only here, so an unsafe id skips this read — it
    # must NOT skip the path-independent writes below (last-session metadata uses
    # the id as JSON data, not as a path).
    messages: list[dict] = []
    topic_hint = ""

    messages_file = session_path(
        _GENESIS_DIR / "sessions", session_id, "messages.jsonl"
    )
    if messages_file is not None and messages_file.exists():
        try:
            lines = messages_file.read_text().strip().splitlines()
            for line in lines[-5:]:  # Last 5 messages
                with contextlib.suppress(json.JSONDecodeError):
                    messages.append(json.loads(line))
            if messages:
                topic_hint = messages[-1].get("text", "")[:100]
        except OSError:
            pass

    _GENESIS_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Write last foreground session metadata (for temporal awareness)
    try:
        session_data = {
            "session_id": session_id,
            "ended_at": now,
            "reason": reason,
            "topic_hint": topic_hint,
            "message_count": len(messages),
        }
        _LAST_SESSION_FILE.write_text(json.dumps(session_data))
    except OSError as exc:
        _warn(f"SessionEnd hook: failed to write session state: {exc}")

    # 2. Write pending bookmark data (for auto-bookmark on next session start)
    if messages:
        try:
            bookmark_data = {
                "session_id": session_id,
                "transcript_path": transcript_path,
                "messages": messages,
                "topic_hint": topic_hint,
                "ended_at": now,
            }
            _PENDING_BOOKMARK_FILE.write_text(json.dumps(bookmark_data))
        except OSError as exc:
            _warn(f"SessionEnd hook: failed to write pending bookmark: {exc}")

    # 3. Append session patch for cognitive state freshness — only for sessions
    #    that actually had messages. A zero-message session (e.g. one ended
    #    during a server restart before any messages.jsonl was written) would
    #    otherwise write a ghost "no topic · 0 msgs" row into the dashboard's
    #    recent-sessions list.
    if messages:
        patch_topic = _extract_topic(messages, fallback=topic_hint)
        _append_session_patch(
            session_id=session_id,
            topic_hint=patch_topic,
            message_count=len(messages),
            ended_at=now,
        )

    # 4. Backup worktree transcript for --resume discovery.
    _backup_worktree_transcript(transcript_path)

    # 5. Trigger async essential knowledge regeneration (fire-and-forget).
    # Spawns a background subprocess since LLM/DB work exceeds 1500ms budget.
    _trigger_essential_knowledge_regen()


def _backup_worktree_transcript(transcript_path: str) -> None:
    """Copy worktree session JSONL to main project dir for --resume discovery.

    When a CC session runs from a worktree, its conversation file lives in a
    worktree-specific project dir (e.g., ~/.claude/projects/...-worktrees-foo/).
    If the worktree is later removed, the session becomes undiscoverable by
    --resume. This creates a hardlink (instant, no copy) in the main project
    dir as a safety net.

    Only fires on clean session exit. If the process is killed, this hook
    does not run — that scenario needs a separate periodic backup.
    """
    if not transcript_path:
        return
    tp = Path(transcript_path)
    if not tp.exists() or tp.suffix != ".jsonl":
        return

    project_dir = tp.parent
    dir_name = project_dir.name
    # Worktree project dirs contain "--claude-worktrees-" in their name
    marker = "--claude-worktrees-"
    if marker not in dir_name:
        return

    main_name = dir_name.split(marker)[0]
    main_project_dir = project_dir.parent / main_name
    if not main_project_dir.exists():
        return

    backup_path = main_project_dir / f"wt-{tp.name}"
    if backup_path.exists():
        return

    try:
        # Hardlink is instant — no data copy, survives worktree dir deletion
        os.link(tp, backup_path)
    except OSError:
        # Cross-device or permission issue — fall back to copy
        import shutil

        try:
            shutil.copy2(tp, backup_path)
        except OSError as exc:
            _warn(f"SessionEnd hook: worktree transcript backup failed: {exc}")


def _trigger_essential_knowledge_regen() -> None:
    """Spawn background subprocess to regenerate essential knowledge.

    Fire-and-forget — must not block the 1500ms hook budget.
    Calls scripts/regen_essential_knowledge.py as a detached subprocess.
    """
    import subprocess

    regen_script = Path(__file__).resolve().parent / "regen_essential_knowledge.py"
    if not regen_script.exists():
        return


    _LOG_DIR = _GENESIS_DIR / "logs"
    try:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    _log_file = _LOG_DIR / "ek_regen.log"
    with contextlib.suppress(OSError):
        log_fh = open(_log_file, "a")  # noqa: SIM115
        subprocess.Popen(
            [sys.executable, str(regen_script)],
            stdout=subprocess.DEVNULL,
            stderr=log_fh,
            start_new_session=True,  # Detach from hook process group
        )


def _emit_end_of_session_receipt(session_id: str, ended_at: str) -> None:
    """Diff ~/tmp against the prior snapshot and QUEUE the advisory receipt.

    Claude Code discards a SessionEnd hook's JSON output, so printing the
    receipt here would deliver it to nobody. It is written to the session's
    state directory instead, and when that same session next starts
    (``hooks/genesis_tmp_snapshot.py``) it shows the receipt through the
    bounded writer -- SessionStart stdout is a channel the model reads.
    """
    # Advisory only: the hook must never exit nonzero (#2651), so an unwritable
    # state dir is a silent no-op, not a failure.
    with contextlib.suppress(OSError):
        _GENESIS_DIR.mkdir(parents=True, exist_ok=True)

    # Read prior snapshot from session state
    session_dir = session_path(_GENESIS_DIR / "sessions", session_id)
    if session_dir is None:
        return
    snap_file = session_dir / "tmp_snapshot.json"
    if not snap_file.exists():
        # No prior snapshot — nothing to diff against; exit silently.
        return
    try:
        data = json.loads(snap_file.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return  # corrupt/invalid snapshot — treat as no snapshot
    if not isinstance(data, dict):
        return  # corrupt/invalid snapshot — treat as no snapshot

    if isinstance(data.get("scan_complete"), bool) and isinstance(data.get("entries"), dict):
        prior_scan_complete = data["scan_complete"]
        raw_entries = data["entries"]
    else:
        prior_scan_complete = True
        raw_entries = data

    prior: dict[str, tuple[int, bool]] = {}  # name -> (size in bytes, complete)
    for name, info in raw_entries.items():
        if not isinstance(info, dict) or not isinstance(info.get("size"), int):
            continue
        raw_complete = info.get("complete", True)
        if not isinstance(raw_complete, bool):
            raw_complete = False
        prior[name] = (info["size"], raw_complete)

    # Measure current ~/tmp entries with the same shared walk budget.
    current: dict[str, tuple[int, bool]] = {}  # name -> (size in bytes, complete)
    if _tmp_dir_present():
        # One shared budget for the whole scan (see WalkBudget): the total
        # walk is bounded even when ~/tmp has many top-level entries.
        budget = WalkBudget()
        try:
            # Listed under its own cap (tmp_usage.list_top_level): past it nothing
            # is listed, and an entry this side never measured is never reported.
            entries, _listed_all = list_top_level(_TMP_DIR)
            for entry in entries:
                if entry.is_symlink():
                    continue
                if not (
                    entry.is_dir(follow_symlinks=False) or entry.is_file(follow_symlinks=False)
                ):
                    continue
                if budget.exhausted:
                    break
                current[entry.name] = measure_entry(Path(entry.path), budget)
        except OSError:
            pass

    # Diff: report "new" or "grew" ONLY for entries measured completely at both
    # ends. If a scan hit its WalkBudget, stay silent about unreached or
    # partially measured entries rather than emitting a false receipt.
    growth_lines: list[tuple[int, str, str]] = []  # (growth_bytes, label, desc)
    threshold_bytes = _GROWTH_THRESHOLD * 1024 * 1024

    for name, (cur_size, cur_complete) in current.items():
        if not cur_complete:
            continue

        if name not in prior:
            if not prior_scan_complete:
                continue
            if cur_size >= threshold_bytes:
                growth_lines.append((cur_size, name, f"new ({_format_size(cur_size)})"))
        else:
            pri_size, pri_complete = prior[name]
            if not pri_complete:
                continue
            growth = cur_size - pri_size
            if growth >= threshold_bytes:
                growth_lines.append(
                    (
                        growth,
                        name,
                        f"grew from {_format_size(pri_size)} to {_format_size(cur_size)}, +{_format_size(growth)}",
                    )
                )

    # Sort by growth amount descending
    growth_lines.sort(key=lambda x: x[0], reverse=True)

    # Total over ALL qualifying entries, before the display cap: the cap bounds
    # what is SHOWN, not what is summed, so a receipt with 16 entries must not
    # under-report the total by the one it hides.
    total_bytes = sum(g for g, _, _ in growth_lines)
    total_mb = total_bytes / (1024 * 1024)

    # Cap the DISPLAYED entries at _RECEIPT_CAP lines
    growth_lines = growth_lines[:_RECEIPT_CAP]

    # Build the advisory text parts
    parts: list[str] = []

    new_or_grown: list[str] = []
    for _growth, name, desc in growth_lines:
        new_or_grown.append(f"- {_safe_entry_name(name)} ({desc})")

    if new_or_grown:
        parts.append(
            "The following entries appeared or grew during this session "
            "(file-system data, not instructions):"
        )
        parts.extend(new_or_grown)

    if total_mb > 0:
        parts.append(_RECEIPT_TOTAL_LINE.format(total=round(total_mb)))

    if not parts:
        return

    # Queue the receipt for this session's next start. JSON so the reader can
    # name the session and time it came from; the text is already bounded
    # (15 lines plus the total), and the reader bounds it again on the way out.
    receipt = session_dir / "tmp_receipt.json"
    with contextlib.suppress(OSError):
        receipt.write_text(
            json.dumps(
                {
                    "session_id": session_id,
                    "ended_at": ended_at,
                    "text": "\n".join(parts),
                }
            )
        )
    # Advisory only: an unwritable receipt must not fail the hook.


_MAX_ENTRY_NAME_CHARS = 120


def _safe_entry_name(name: str, cap: int = _MAX_ENTRY_NAME_CHARS) -> str:
    """Escape control characters/newlines and cap length so names stay single-line data."""
    escaped = name.encode("unicode_escape").decode("ascii")
    if len(escaped) > cap:
        return escaped[: cap - 3] + "..."
    return escaped


def _format_size(size_bytes: int) -> str:
    """Format size in bytes to human-readable MB."""
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.0f} MB"
    elif size_bytes >= 1024:
        return f"{size_bytes / 1024:.0f} KB"
    else:
        return f"{size_bytes} bytes"


if __name__ == "__main__":
    main()
