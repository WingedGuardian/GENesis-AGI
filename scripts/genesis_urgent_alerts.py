#!/usr/bin/env python3
"""UserPromptSubmit hook: per-prompt session-state tags.

Runs before each user message is processed. Emits one-line session-state
tags to stdout (the harness prepends them to the prompt as context) and
maintains session-scoped state files:
1. Absolute timestamp / session clock (temporal awareness)
2. Charter drift tag ([Charter: … | open: N]; chartered sessions only)
3. MCP recorded-revision nudge — when its captured revision differs from the
   configured runtime checkout; loaded bytes remain unverified; throttled
4. Rolling buffer of the owner's last few prompts (for session bookmarks),
   including the lines typed under a forwarded side-agent note; task
   notifications, peer messages and other harness turns are not buffered
5. /shelve|/unshelve soft hint

This hook does NOT inject Telegram-style OUTREACH alerts into the prompt —
those flooded every prompt as a duplicate channel and were removed
2026-04-09 (delivered via the outreach pipeline instead). The tags above are
lightweight session STATE, each fail-open, not alerts. Filename retained to
avoid churn in .claude/settings.json — TODO: rename to
genesis_session_state.py in a follow-up cleanup.

Reads hook input from stdin as JSON:
  {"session_id": "...", "prompt": "...", ...}

Reads session start timestamp from ~/.genesis/session_start (written by
the SessionStart hook). Falls back to a 10-minute lookback if file missing.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import pathname2url

# The shared hook-input helper lives in scripts/hooks/; this script runs from
# scripts/ (a different sys.path[0]), so add the hooks dir before importing it.
sys.path.insert(0, str(Path(__file__).resolve().parent / "hooks"))
from hook_input import session_path  # noqa: E402
from hook_output import BoundedStdout  # noqa: E402


def _db_is_fenced(db_path) -> bool:
    """Admission fence, fail-closed: unknown state reads as fenced."""
    try:
        from db_admission_check import database_is_fenced

        return database_is_fenced(db_path)
    except Exception:
        return True

# Load secrets.env so USER_TIMEZONE and other env vars are available
# before any genesis module imports (which may read os.environ at import time).
# Resolved as genesis.env.secrets_path() resolves it, by loading the stdlib-only
# resolver module by path (the genesis package is not importable yet here).
def _resolve_secrets_file(repo: Path) -> Path:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_genesis_secrets_location", repo / "src" / "genesis" / "secrets_location.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.resolve(environ=os.environ, repo_root=repo)


_SECRETS_PATH = _resolve_secrets_file(Path(__file__).resolve().parent.parent)
if _SECRETS_PATH.is_file():
    try:
        from dotenv import load_dotenv
        load_dotenv(str(_SECRETS_PATH), override=False)
    except ImportError:
        pass

_FLAG = Path.home() / ".genesis" / "cc_context_enabled"
_SESSION_START_FILE = Path.home() / ".genesis" / "session_start"
_GENESIS_DIR = Path.home() / ".genesis"
_FALLBACK_LOOKBACK_MINUTES = 10
_MAX_BUFFER_LINES = 5
_MAX_MSG_LENGTH = 200

_SHELVE_PATTERN = re.compile(r"/(?:shelve|unshelve)\b", re.IGNORECASE)

# Re-nudge a stale session at most this often (staleness persists until the
# session restarts, but a single scrolled-away banner is easy to miss, so a
# quiet periodic reminder is worth more than a once-ever one).
_STALENESS_COOLDOWN_S = 3 * 3600


def _get_session_start() -> str:
    """Get session start ISO timestamp. Falls back to 10 min ago."""
    if _SESSION_START_FILE.exists():
        try:
            return _SESSION_START_FILE.read_text().strip()
        except Exception:
            pass
    return (datetime.now(UTC) - timedelta(minutes=_FALLBACK_LOOKBACK_MINUTES)).isoformat()


def _format_day_time(iso: str) -> str:
    """Format ISO timestamp as 'Mon 14:32' in user's timezone."""
    try:
        from genesis.util.tz import fmt as _tz_fmt

        return _tz_fmt(iso, "%a %H:%M")
    except ImportError:
        # Fallback if genesis not importable
        try:
            dt = datetime.fromisoformat(iso)
            return dt.strftime("%a %H:%M")
        except (ValueError, TypeError):
            return "unknown"
    except (ValueError, TypeError):
        return "unknown"


def _session_dir(session_id: str) -> Path | None:
    """The per-session state dir, or None when the id is not a safe path component.

    Every path in this module that interpolates ``session_id`` goes through here,
    so a traversal id (``../..``) cannot escape ``~/.genesis/sessions/`` — two of
    the call sites ``mkdir(parents=True)``, so an escape would CREATE directories.
    One chokepoint rather than four hand-copied checks (see hook_input).
    """
    return session_path(_GENESIS_DIR / "sessions", session_id)


def _emit_temporal_context(session_id: str, now: datetime) -> None:
    """Emit absolute timestamp context line."""
    started = _format_day_time(_get_session_start()) if session_id else ""

    # Read last prompt time from session-scoped state
    session_dir = _session_dir(session_id)
    last_prompt_file = session_dir / "last_prompt_time" if session_dir else None
    last_msg = ""
    if last_prompt_file is not None and last_prompt_file.exists():
        with contextlib.suppress(OSError):
            last_msg = _format_day_time(last_prompt_file.read_text().strip())

    try:
        from genesis.util.tz import fmt as _tz_fmt

        clock = _tz_fmt(now.isoformat())
    except ImportError:
        clock = now.strftime("%a %Y-%m-%d %H:%M UTC")
    parts = [f"Clock: {clock}"]
    if session_id:
        parts.extend((f"Session: {session_id[:8]}", f"Started: {started}"))
    if last_msg:
        parts.append(f"Last msg: {last_msg}")

    _say(f"[{' | '.join(parts)}]")


def _owner_text(prompt: str) -> str:
    """The part of ``prompt`` the owner wrote: typed, pasted or sent through a
    channel, or the lines typed under a forwarded side-agent note; "" when none
    of it is theirs.

    Judged on the whole prompt, before it is cut for the buffer (a cut
    notification has no closing tag and would read as the owner's). A task
    notification, a peer session's message, a side-agent note with nothing
    typed under it, a usage-limit continuation and a harness line are not the
    owner's. The whole prompt when the classifier cannot be used, which buffers
    every prompt as before it existed; stderr says so, so a buffer filling with
    harness text again is explained.
    """
    try:
        from genesis.memory.turn_kind import owner_text

        return owner_text(prompt)
    except Exception as exc:  # noqa: BLE001 - any failure falls back to buffering
        print(
            f"genesis_urgent_alerts: turn kind unavailable ({type(exc).__name__}); "
            "buffering every prompt",
            file=sys.stderr,
        )
        return prompt


def _buffer_message(session_id: str, prompt: str, now: datetime) -> None:
    """Stamp this turn's time, and append the owner's prompt to the
    session-scoped rolling buffer.

    Only the owner's own text is buffered (``_owner_text``): session
    end builds its bookmark and topic from this file, and the stop hook reads
    its last line as this turn's prompt when the line's timestamp equals the
    stamp written here.
    """
    session_dir = _session_dir(session_id)
    if session_dir is None:
        return
    session_dir.mkdir(parents=True, exist_ok=True)

    messages_file = session_dir / "messages.jsonl"
    last_prompt_file = session_dir / "last_prompt_time"

    # Write current timestamp for next temporal context
    with contextlib.suppress(OSError):
        last_prompt_file.write_text(now.isoformat())

    text = _owner_text(prompt)
    if not text:
        return

    # Append truncated message to rolling buffer
    entry = json.dumps({
        "text": text[:_MAX_MSG_LENGTH],
        "timestamp": now.isoformat(),
    })

    try:
        # Read existing lines, keep last N-1, append new
        existing: list[str] = []
        if messages_file.exists():
            existing = messages_file.read_text().strip().splitlines()
        existing = existing[-((_MAX_BUFFER_LINES) - 1):]
        existing.append(entry)
        messages_file.write_text("\n".join(existing) + "\n")
    except OSError:
        pass


def _check_shelve_hint(prompt: str) -> None:
    """Detect /shelve or /unshelve and emit a soft hint."""
    if _SHELVE_PATTERN.search(prompt):
        _say(
            "The user may be asking to bookmark this session. "
            "If that's their intent, use the bookmark_shelve or "
            "bookmark_unshelve MCP tool."
        )


def _ro_uri(db_path: Path) -> str:
    """A WAL-aware read-only SQLite URI for ``db_path``, percent-encoding the path.

    ``sqlite3.connect(f"file:{path}?mode=ro", uri=True)`` silently opens the WRONG
    (empty) database if the filesystem path contains a URI-special char: a ``?`` or
    ``#`` truncates the path there (verified — SQLite then reads a different file and
    the query hits "no such table"), so the read fails closed to ``None`` on an install
    whose repo path contains one. ``pathname2url`` percent-encodes the path (``?``→%3F,
    ``#``→%23, space→%20, ``%``→%25); SQLite decodes it back, so the real DB opens.
    Idempotent on an ordinary path (no special chars → unchanged).
    """
    return f"file:{pathname2url(str(db_path))}?mode=ro"


# The tag runs on EVERY prompt, so it is bounded on three axes: rows shown,
# characters per row, and total bytes. Generous enough that an ordinary ledger
# renders whole; the caps exist so a pathological one cannot flood every turn.
_TAG_MAX_ROWS = 8
_TAG_ROW_CHARS = 140
_TAG_MISSION_CHARS = 80
# Sized so _TAG_MAX_ROWS rows still fit once ids render in FULL: worst case is
# 8 x (32-hex id + 140 chars + a 32-hex escalation id) = 2,004 bytes MEASURED.
# At the old 1,500 the trim would quietly drop rows the inventory promised to
# list — the count-instead-of-inventory defect, reintroduced by its own cap.
_TAG_MAX_BYTES = 2_200


# This hook writes to UserPromptSubmit, which IS a model-facing event: its
# stdout is subject to the same 10,000-char persistence as SessionStart, and
# above it the WHOLE turn's injection is filed behind a preview. Nothing here
# was bounded in total before (per-emitter caps only), and this file grew by up
# to _TAG_MAX_BYTES per prompt when the count became an inventory. One writer
# for the whole hook, so the total cannot cross the cap however many emitters
# fire in one turn.
_OUT = BoundedStdout(label="urgent-alerts")


def _say(text: str) -> None:
    """Emit one model-facing line, bounded by the shared harness cap."""
    _OUT.emit(text, block="urgent-alerts")


def _escalation_dedup_key(ledger_id: str) -> str:
    """`follow_ups.dedup_key` linking a ledger row to its escalation follow-up.

    Inlined rather than imported: this hook is stdlib-only by design (a broken
    venv must never wedge a prompt). `genesis.session_awareness.ledger_escalation_link`
    owns the formula; `tests/test_scripts/test_urgent_alerts_charter_tag.py`
    asserts THIS function equals the package one, so a change there that this
    does not follow fails loudly instead of silently unlinking every row.
    """
    import hashlib

    return hashlib.sha256(f"ledger_escalation|{ledger_id}".encode()).hexdigest()


def _emit_charter_tag(session_id: str) -> None:
    """Per-prompt ledger INVENTORY: the head line plus one line per open row.

    This used to print a COUNT — `[Charter: <label> | open: N]`. A count is
    indistinguishable from N items already handled, and that is not theoretical:
    a session ran seven days with three founding agreements open behind exactly
    that number while the model read past it every turn. The same
    count-instead-of-inventory defect had just been fixed in the merge gate.
    So every open row is NAMED here, with the id `session_ledger_update` needs.

    The label degrades honestly too. With no mission set the old tag fell back to
    the origin prompt's first 60 characters, which for a spoken prompt is a
    half-formed clause that reads as noise — so after a compaction (when the
    purpose IS knowable) it says the field is UNSET instead, and names the tool
    that fills it.

    Read-only stdlib sqlite3, mode=ro URI (WAL-aware — never immutable=1, which
    misses un-checkpointed writes), 500ms connect / 300ms busy budget: this runs
    on EVERY prompt and must never cost the user anything. Omitted entirely when
    the session has no charter row yet (pre-first-compaction — the origin is
    still in context), the DB/table is missing (un-migrated install), or the DB
    is locked. "open: 0" IS shown for a chartered session — a clear ledger is
    signal.
    """
    try:
        root = os.environ.get("GENESIS_REPO_ROOT", "")
        db = (Path(root) if root else Path.home() / "genesis") / "data" / "genesis.db"
        if not db.exists() or _db_is_fenced(db):
            return
        conn = sqlite3.connect(_ro_uri(db), uri=True, timeout=0.5)
        try:
            conn.execute("PRAGMA busy_timeout=300")
            row = conn.execute(
                "SELECT mission, origin_prompt, compaction_count FROM session_charters"
                " WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return
            rows = conn.execute(
                # ORDER BY created_at, id — see the same query in
                # genesis_session_context.py. `created_at` ties (rows added in
                # the same second), and at the LIMIT a tie makes the rendered
                # SUBSET arbitrary: the inventory can list a different set of
                # rows on each prompt while the ledger has not changed. The id
                # is unique, so it settles the order.
                "SELECT id, text, status FROM session_ledger WHERE session_id = ?"
                " AND status IN ('open','in_progress') ORDER BY created_at, id LIMIT ?",
                (session_id, _TAG_MAX_ROWS),
            ).fetchall()
            (open_n,) = conn.execute(
                "SELECT COUNT(*) FROM session_ledger WHERE session_id = ?"
                " AND status IN ('open','in_progress')",
                (session_id,),
            ).fetchone()
            escalations = {}
            try:
                # Own guard: an install without the follow_ups table (or without
                # the dedup index) renders exactly as it did before.
                keys = {_escalation_dedup_key(str(r[0])): str(r[0]) for r in rows}
                if keys:
                    placeholders = ",".join("?" * len(keys))
                    for fid, dk in conn.execute(
                        "SELECT id, dedup_key FROM follow_ups"  # noqa: S608
                        # Interpolates only '?' placeholders; values are bound.
                        f" WHERE dedup_key IN ({placeholders})",
                        tuple(keys),
                    ).fetchall():
                        if keys.get(dk):
                            escalations[keys[dk]] = str(fid)
            except Exception:
                escalations = {}
        finally:
            conn.close()
        mission, origin, compactions = row[0], row[1], row[2] or 0
        # One line, like the ledger rows below: any session may write a
        # foreground session's mission, and a kept newline would print a line
        # of its own that reads as Genesis's.
        label = " ".join((mission or "").split())
        first_line = next((ln for ln in (origin or "").strip().splitlines() if ln.strip()), "")
        if not label and not first_line:
            # A STUB row: the PreCompact hook creates the row and fills the
            # origin later, so "no mission" here does not mean drift \u2014 it means
            # there is no charter yet. Checked BEFORE the drift branch, which
            # would otherwise nag about an unset mission on a charter that does
            # not exist (caught by the omission-matrix test).
            return
        if label:
            label = "mission: " + label[:_TAG_MISSION_CHARS] + (
                "\u2026" if len(label) > _TAG_MISSION_CHARS else ""
            )
        elif compactions >= 1:
            label = (
                f"mission: UNSET after {compactions} compactions"
                " \u2014 session_charter_update"
            )
        else:
            snippet = first_line[:60] + ("\u2026" if len(first_line) > 60 else "")
            label = f'origin: "{snippet}"'

        head = f"[Ledger open: {open_n} | {label}]"
        body_lines = []
        for rid, text, status in rows:
            mark = " [~]" if status == "in_progress" else ""
            # Collapse whitespace at RENDER. `db/crud/session_charters._one_line`
            # applies this on WRITE, which cannot reach rows already at rest: on
            # an install upgraded across that change a legacy row still carries
            # its embedded newline, and this tag emits one line PER ROW — so the
            # row renders as two and the second reads as a genuine ledger row in
            # Genesis's own voice. Inlined because this hook is stdlib-only by
            # design; same formula as the write side and as the charter block's
            # `_row_one_line`, pinned by a parity test.
            body = " ".join(str(text or "").split())
            if len(body) > _TAG_ROW_CHARS:
                body = body[:_TAG_ROW_CHARS] + "\u2026"
            link = ""
            fid = escalations.get(str(rid))
            if fid:
                link = f" \u2192 escalated: follow_up {fid}"
            # FULL ids, not an 8-char prefix. `session_ledger_update` passes its
            # argument straight into `WHERE id = ?` with no prefix resolution,
            # so a prefix shown here returns "No ledger item with id ..." \u2014 an
            # inventory whose whole purpose is letting the next turn CLOSE a row
            # must name something that tool accepts.
            body_lines.append(f"- {rid}{mark} {body}{link}")

        # Trim rows to fit the byte cap, then RECOMPUTE the overflow pointer for
        # what actually rendered. A first version popped lines off the end, which
        # ate the pointer FIRST and left a truncated list looking complete \u2014
        # count-instead-of-inventory reintroduced by the very cap meant to keep
        # the inventory affordable (MEASURED: 12 open rows rendered as 7, no
        # pointer). The pointer is the one line that must survive: it is what
        # says "this list is not all of it".
        def _assemble(lines: list[str]) -> str:
            shown = len(lines)
            tail = (
                [
                    f"\u2026and {open_n - shown} more \u2014 see"
                    f" ~/.genesis/sessions/{session_id}/charter.md"
                ]
                if open_n > shown
                else []
            )
            return "\n".join([head, *lines, *tail])

        tag = _assemble(body_lines)
        while len(tag.encode("utf-8")) > _TAG_MAX_BYTES and body_lines:
            body_lines.pop()
            tag = _assemble(body_lines)
        _say(tag)
    except Exception:
        return  # fail-open: a tag miss must never surface as an error


def _claude_ancestor_pid() -> int | None:
    """The owning interactive ``claude`` session pid for this hook, or None.

    This hook runs as ``claude → genesis-hook launcher → python``, so the
    session's ``claude`` process is an ANCESTOR (not necessarily the direct
    parent). Walk the ppid chain (bounded, never loops on a cycle) to the first
    ``comm == "claude"``. ``/proc/<pid>/{comm,stat}`` are world-readable — no
    ptrace gate. Fail-open None on any read/parse failure (a nudge miss must
    never cost the user)."""
    pid = os.getpid()
    for _ in range(16):
        try:
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            return None
        if comm == "claude":
            return pid
        try:
            # After the last ')' (comm may contain spaces/')'): state=field3=idx0,
            # ppid=field4=idx1.
            ppid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return None
        if ppid <= 1 or ppid == pid:
            return None
        pid = ppid
    return None


def _last_successful_deploy(db_path: Path) -> tuple[str, str] | None:
    """``(completed_at, new_commit)`` of the newest successful deploy, or None.

    Read-only stdlib sqlite3 (``mode=ro`` URI — WAL-aware, never ``immutable=1``
    which misses un-checkpointed writes), tight budget: runs on EVERY prompt.
    Mirrors ``db.crud.update_history.last_successful_update`` exactly (same
    ``status='success'`` filter + ``datetime(completed_at)`` ordering) but
    stdlib-only so the hook never imports aiosqlite. None on any failure."""
    if not db_path.exists() or _db_is_fenced(db_path):
        return None
    try:
        conn = sqlite3.connect(_ro_uri(db_path), uri=True, timeout=0.5)
        try:
            conn.execute("PRAGMA busy_timeout=300")
            row = conn.execute(
                "SELECT completed_at, new_commit FROM update_history "
                "WHERE status = 'success' ORDER BY datetime(completed_at) DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if not row or not row[0] or not row[1]:
        return None
    return str(row[0]), str(row[1])


def _staleness_message(spawn_commit: str, current_commit: str | None) -> str | None:
    """A nondirectional recorded-revision notice, independent of deploy history."""
    from genesis.observability.commit_identity import DIFFERENT_RECORDED_REVISION, recorded_revision

    if recorded_revision(spawn_commit, current_commit) != DIFFERENT_RECORDED_REVISION:
        return None
    return (
        "[MCP revision: recorded launch revision differs from current checkout "
        f"({spawn_commit[:8]} → {current_commit[:8]}); loaded bytes unverified]"
    )


def _staleness_throttled(session_id: str, now: datetime) -> bool:
    """True if a staleness nudge fired within the cooldown for this session.

    Best-effort: an unreadable/absent/garbled marker → not throttled (emit),
    consistent with the fail-open posture (better a repeat nudge than a missed
    stale-code warning). A marker timestamp in the FUTURE (clock stepped back, or a
    hand-edited file) is likewise treated as NOT throttled: a negative elapsed is
    always < cooldown, which would otherwise wedge the nudge OFF until wall-clock
    catches up + a full cooldown — suppressing a genuine stale-code warning."""
    sdir = _session_dir(session_id)
    if sdir is None:
        return False
    marker = sdir / "staleness_last_nudge"
    try:
        last = datetime.fromisoformat(marker.read_text().strip())
        elapsed = (now - last).total_seconds()
    except (OSError, ValueError, TypeError):
        # unreadable / garbled / tz-naive (aware-minus-naive raises TypeError) →
        # not throttled (emit), fail-open toward surfacing the stale-code warning.
        return False
    if elapsed < 0:
        return False  # future marker → do not suppress; emit
    return elapsed < _STALENESS_COOLDOWN_S


def _record_staleness_nudge(session_id: str, now: datetime) -> bool:
    """Stamp the per-session cooldown marker. Returns True iff it persisted.

    A persistently unwritable ``~/.genesis/sessions/`` would otherwise let the
    nudge print on EVERY prompt — the absent/unreadable-marker path in
    ``_staleness_throttled`` reads as "not throttled" (fail-open toward emitting).
    Returning False lets the caller SUPPRESS instead of spam, so a broken
    filesystem degrades to silence, not a per-prompt banner."""
    sdir = _session_dir(session_id)
    if sdir is None:
        return False
    marker = sdir / "staleness_last_nudge"
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(now.isoformat())
        return True
    except OSError:
        return False


def _emit_staleness_nudge(session_id: str, now: datetime) -> None:
    """Compare this session's validated spawn record with runtime checkout HEAD.

    No claim about loaded bytes, history direction, or server reload follows
    from this comparison. Read failures skip the optional line; the existing
    session cooldown and bounded output remain authoritative.
    """
    try:
        from genesis.observability.cc_slots import read_proc_start_iso
        from genesis.observability.commit_identity import read_runtime_head
        from genesis.observability.mcp_spawn_store import (
            enumerate_spawn_slots,
            read_spawn_identity,
        )

        pid = _claude_ancestor_pid()
        if pid is None:
            return
        # Find THIS session's slot by matching its claude pid in the spawn plane
        # (env GENESIS_SLOT would also work, but a pid match can't be fooled by an
        # inherited/stale slot value and mirrors the dashboard badge's join).
        slot = next((s for s, rpid, _sat in enumerate_spawn_slots() if rpid == pid), None)
        if slot is None:
            return
        ident = read_spawn_identity(slot, pid, read_proc_start_iso(pid))
        if ident is None:
            return
        if _staleness_throttled(session_id, now):
            return
        msg = _staleness_message(ident[0], read_runtime_head())
        if not msg:
            return
        # Persist the cooldown BEFORE printing: if the marker can't be written
        # (unwritable session dir), suppress rather than spam the banner on every
        # prompt — the absent-marker throttle path reads as "not throttled".
        if not _record_staleness_nudge(session_id, now):
            return
        _say(msg)
    except Exception:
        return  # fail-open: a nudge miss must never surface as an error


def main() -> None:
    # Skip if Genesis context is disabled
    if not _FLAG.exists():
        return

    # Skip for Genesis-dispatched sessions (they have their own alert path)
    if os.environ.get("GENESIS_CC_SESSION") == "1":
        return

    # Parse hook input from stdin
    try:
        raw = sys.stdin.read()
        hook_input = json.loads(raw) if raw.strip() else {}
    except (json.JSONDecodeError, OSError):
        hook_input = {}

    session_id = hook_input.get("session_id", "")
    prompt = hook_input.get("prompt", "")
    now = datetime.now(UTC)

    # 1. Temporal context (always, even if no session_id)
    if "--external-context" in sys.argv:
        _emit_temporal_context("", now)
        if prompt:
            _check_shelve_hint(prompt)
        return

    if session_id:
        _emit_temporal_context(session_id, now)
        # 1a. Charter drift tag (chartered sessions only; fail-open)
        _emit_charter_tag(session_id)
        # 1b. MCP recorded-revision difference (throttled; read failure is silent).
        _emit_staleness_nudge(session_id, now)

    # 2. Stamp the turn; buffer the prompt for bookmarks when it is the owner's
    if session_id and prompt:
        _buffer_message(session_id, prompt, now)

    # 3. Shelve/unshelve hint
    if prompt:
        _check_shelve_hint(prompt)

    # A cut here has no mirror to point at — this hook writes no per-part file —
    # so the in-band marker degrades to "(no mirror)" and the tail is simply
    # gone. Say so on stderr rather than losing it silently: silent truncation of
    # model-facing output is the exact failure this module was written for, and a
    # consumer that adopts the writer without adopting its mirror contract keeps
    # only half the protection. Latent today (this hook's realistic total is a
    # few KB), but the charter tag is now an inventory that grows with the
    # ledger — the same direction that took SessionStart over the cliff.
    # A durable mirror for this hook is tracked separately.
    if _OUT.cut:
        block, dropped = _OUT.cut
        print(
            f"[urgent_alerts] output CUT at {block!r} — {dropped} chars dropped with no mirror",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
