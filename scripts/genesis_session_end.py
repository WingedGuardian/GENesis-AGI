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

Skips background sessions (GENESIS_CC_SESSION=1).
Also emits an end-of-session receipt diffing ~/tmp against the snapshot
recorded at SessionStart.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

# The shared hook-input helper lives in scripts/hooks/; this script runs from
# scripts/ (a different sys.path[0]), so add the hooks dir before importing it.
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
from hook_input import session_path  # noqa: E402
from hook_output import print_json_bounded  # noqa: E402

_FLAG = Path.home() / ".genesis" / "cc_context_enabled"
_GENESIS_DIR = Path.home() / ".genesis"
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
        print(f"SessionEnd hook: failed to write session patch: {exc}", file=sys.stderr)


def main() -> None:
    if not _FLAG.exists():
        return

    # Skip Genesis-dispatched background sessions
    if os.environ.get("GENESIS_CC_SESSION") == "1":
        return

    # Parse hook input from stdin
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
            import contextlib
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
        print(f"SessionEnd hook: failed to write session state: {exc}", file=sys.stderr)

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
            print(f"SessionEnd hook: failed to write pending bookmark: {exc}", file=sys.stderr)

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

    # 4. If session ran in a worktree, backup transcript to main project dir.
    if transcript_path:
        _backup_worktree_transcript(transcript_path)

    # 5. Trigger async essential knowledge regeneration (fire-and-forget).
    # Spawns a background subprocess since LLM/DB work exceeds 1500ms budget.
    _trigger_essential_knowledge_regen()

    # 6. End-of-session receipt: diff ~/tmp against the snapshot recorded at
    #    SessionStart, emit an advisory that lists new entries and entries that
    #    grew by at least 100 MB, largest first, capped at 15 lines, with total.
    _emit_end_of_session_receipt(session_id, now)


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
            print(
                f"SessionEnd hook: worktree transcript backup failed: {exc}",
                file=sys.stderr,
            )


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
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    _log_file = _LOG_DIR / "ek_regen.log"
    import contextlib
    with contextlib.suppress(OSError):
        log_fh = open(_log_file, "a")  # noqa: SIM115
        subprocess.Popen(
            [sys.executable, str(regen_script)],
            stdout=subprocess.DEVNULL,
            stderr=log_fh,
            start_new_session=True,  # Detach from hook process group
        )


def _emit_end_of_session_receipt(session_id: str, ended_at: str) -> None:
    """Diff ~/tmp against the prior snapshot and emit an advisory receipt."""
    _GENESIS_DIR.mkdir(parents=True, exist_ok=True)

    # Read prior snapshot from session state
    sessions_dir = Path.home() / ".genesis" / "sessions"
    session_dir = session_path(sessions_dir, session_id)
    prior: dict[str, int] = {}  # name -> size in bytes
    if session_dir is not None:
        snap_file = session_dir / "tmp_snapshot.json"
        if not snap_file.exists():
            # No prior snapshot — nothing to diff against; exit silently.
            return
        try:
            data = json.loads(snap_file.read_text())
            prior = {
                name: info["size"]
                for name, info in data.items()
                if isinstance(info, dict) and "size" in info
            }
        except (json.JSONDecodeError, OSError, KeyError):
            return  # corrupt/invalid snapshot — treat as no snapshot

    # Record current snapshot of ~/tmp for future sessions
    tmp_dir = Path.home() / "tmp"
    current: dict[str, int] = {}  # name -> size in bytes
    if tmp_dir.exists():
        try:
            for entry in sorted(tmp_dir.iterdir()):
                if entry.is_dir() or entry.is_file():
                    try:
                        current[entry.name] = entry.stat().st_size
                    except OSError:
                        continue
        except OSError:
            pass

    # Diff: find new entries and entries that grew by at least 100 MB
    growth_lines: list[tuple[int, str, str]] = []  # (growth_bytes, label, desc)

    all_names = set(current) | set(prior)

    for name in all_names:
        cur_size = current.get(name, 0)
        pri_size = prior.get(name, 0)
        growth = cur_size - pri_size

        if name not in prior:
            # New entry: include only if >= 100 MB growth (its full size)
            if cur_size >= _GROWTH_THRESHOLD * 1024 * 1024:
                growth_lines.append((cur_size, name, f"new ({_format_size(cur_size)})"))
        elif growth >= _GROWTH_THRESHOLD * 1024 * 1024:
            # Grew by at least 100 MB
            growth_lines.append((growth, name, f"grew from {_format_size(pri_size)} to {_format_size(cur_size)}, +{_format_size(growth)}"))
        # else: shrunk or unchanged — omit

    # Sort by growth amount descending, cap at _RECEIPT_CAP lines
    growth_lines.sort(key=lambda x: x[0], reverse=True)
    growth_lines = growth_lines[:_RECEIPT_CAP]

    # Build the advisory text parts
    parts: list[str] = []

    new_or_grown: list[str] = []
    for _growth, name, desc in growth_lines:
        new_or_grown.append(f"- {name} ({desc})")

    if new_or_grown:
        parts.append("The following entries appeared or grew during this session:")
        parts.extend(new_or_grown)

    # Total size of all qualifying entries
    total_bytes = sum(g for g, _, _ in growth_lines)
    total_mb = total_bytes / (1024 * 1024)

    if total_mb > 0:
        parts.append(_RECEIPT_TOTAL_LINE.format(total=round(total_mb)))

    # Output through the bounded-output writer. SessionEnd does not reach the
    # model via bare stdout, so we use the JSON channel.
    if parts:
        context = "\n".join(parts)
        _ = print_json_bounded(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionEnd",
                    "additionalContext": context,
                }
            },
            text_keys=("hookSpecificOutput.additionalContext",),
        )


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
