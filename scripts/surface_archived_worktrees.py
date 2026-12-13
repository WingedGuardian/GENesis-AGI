#!/usr/bin/env python3
"""SessionStart hook: tell a resuming session its worktrees were archived.

The daily reaper (`scripts/worktree_lifecycle.py`) archives a stale worktree
to the trash and records it in the tombstone index, but nothing told the
session that was working in it: a session paused for several days found its
worktree missing on resume, with a failed `cd` as the first signal (issue
#2406). This hook is the SessionStart half of the fix (the other half is the
`additionalContext` advisory `worktree_cwd_guard` emits when a command names
an archived path): at session start it injects one notice per worktree the
reaper archived recently, naming when, which lane, how many days cold, and
the exact `--recover` command. Reader and formatter live in
`scripts/hooks/worktree_archive_notice.py`, shared with the guard.

Selection is deliberately narrow, because this runs in EVERY session's
context, most of which never touched the archived trees:

* only archives from the last `_RECENT_DAYS` days, still absent from disk;
* at most `_MAX_SURFACED` notices, newest first, with the overflow named;
* each notice is shown to a given session ONCE. A per-session sidecar under
  `~/.genesis/` records the trash-entry names already surfaced to that
  session id, so a resumed session sees worktrees archived while it was
  paused, and a session that starts daily is not re-told every morning. A
  fresh session id has an empty record and sees the recent set once.

Read-mostly: the only write is that sidecar, and failing to write it only
risks a repeat notice next start. `GENESIS_CC_SESSION=1` (Genesis-dispatched
background sessions) and `GENESIS_ARCHIVED_WORKTREES_DISABLED=1` silence it.
Fail-open, loudly: an unexpected error prints ONE fixed-shape line so "no
archived worktrees" is never what a broken hook looks like, and session start
is never blocked. Output routes through `hook_output.BoundedStdout`.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
from hook_output import BoundedStdout  # noqa: E402

#: Archives older than this are not surfaced at SessionStart. The guard
#: advisory still names them when a command refers to the path; this window
#: only bounds what an unrelated fresh session is told unprompted.
_RECENT_DAYS = 30

#: In-code clamp on notices per session start. Not config: a bound an overlay
#: could raise is not a bound (see surface_pr_updates.py).
_MAX_SURFACED = 5

_SIDECAR_NAME = "archived-worktree-surfaced.json"


def _sidecar_path() -> Path:
    return Path.home() / ".genesis" / _SIDECAR_NAME


def _load_shown(sid: str) -> set[str]:
    """Trash-entry names already surfaced to `sid`. Any unreadable or
    malformed sidecar reads as "nothing shown yet" -- the failure direction
    is one repeat notice, never a lost one."""
    try:
        data = json.loads(_sidecar_path().read_text(encoding="utf-8"))
        entry = data.get(sid) if isinstance(data, dict) else None
        names = entry.get("names") if isinstance(entry, dict) else None
        if isinstance(names, list):
            return {name for name in names if isinstance(name, str)}
    except (OSError, ValueError):
        pass
    return set()


def _save_shown(sid: str, names: set[str], now: datetime) -> None:
    """Record `names` as surfaced to `sid`, pruning other sessions' entries
    older than the recency window so the sidecar cannot grow without bound.
    Best-effort: every failure is suppressed (a repeat notice is the cost)."""
    try:
        path = _sidecar_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        cutoff = now.timestamp() - _RECENT_DAYS * 86400
        pruned = {}
        for other, entry in data.items():
            if not isinstance(entry, dict):
                continue
            try:
                shown_at = datetime.fromisoformat(str(entry.get("at", ""))).timestamp()
            except (ValueError, TypeError, OverflowError):
                continue
            if shown_at >= cutoff:
                pruned[other] = entry
        existing = _load_shown(sid)
        pruned[sid] = {
            "at": now.isoformat(),
            "names": sorted(existing | set(names)),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(pruned), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def main() -> None:
    if os.environ.get("GENESIS_ARCHIVED_WORKTREES_DISABLED") == "1":
        return
    # Genesis-dispatched (background) sessions must not consume the notices:
    # nobody is there to act on them, and the next foreground session (or the
    # same session resumed in foreground) has not been told yet.
    if os.environ.get("GENESIS_CC_SESSION") == "1":
        return

    out = BoundedStdout(label="archived-worktrees")
    try:
        import worktree_archive_notice as notice_mod
        from hook_input import is_safe_session_id, read_payload, session_id

        sid = session_id(read_payload(), default="")
        if not is_safe_session_id(sid):
            # Without a safe session id there is no per-session dedup key, and
            # an unkeyed global one would consume the notice for the wrong
            # session. Say nothing this start.
            return

        records = notice_mod.recent_archives(days=_RECENT_DAYS)
        if not records:
            return
        shown = _load_shown(sid)
        fresh = [r for r in records if r.get("name") not in shown]
        if not fresh:
            return

        lines = [notice_mod.format_notice(r) for r in fresh[:_MAX_SURFACED]]
        if len(fresh) > _MAX_SURFACED:
            lines.append(
                f"And {len(fresh) - _MAX_SURFACED} more archived "
                "worktree(s): python3 scripts/worktree_lifecycle.py --list-trash"
            )
        text = "[Worktrees] Archived by the worktree reaper recently:\n" + "\n".join(
            f"- {line}" for line in lines
        )
        out.emit(text, block="archived-worktrees")
        _save_shown(
            sid,
            {str(r.get("name")) for r in fresh[:_MAX_SURFACED] if r.get("name")},
            datetime.now(UTC),
        )
    except Exception as exc:  # noqa: BLE001 -- fail open, loudly, never block
        out.emit(
            f"[Worktrees] archived-worktree surfacing FAILED "
            f"({type(exc).__name__[:40]}) -- read 'no archived worktrees' as "
            "UNKNOWN this session, not as none. Trace in the hook debug log."
        )
        traceback.print_exc(file=sys.stderr)


if __name__ == "__main__":
    main()
