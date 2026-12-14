#!/usr/bin/env python3
"""Tell a session that a worktree it refers to was archived by the reaper.

The reaper (`scripts/worktree_lifecycle.py`) archives a stale worktree to the
trash as a tarball plus metadata, and records it in the tombstone index. Nothing
told the session that was working in that worktree: on resume its first signal
was a failed `cd` or `git -C`, easily read as "the work was lost" rather than
"the work was archived and can be recovered" (issue #2406).

This module is the read side of that durable record, shared by the two surfaces
that can reach the session:

* ``worktree_cwd_guard`` (PreToolUse): when a Bash command names a path inside
  an archived worktree, emit an advisory naming when and why it was archived
  and the exact ``--recover`` command. Keyed by the path the command itself
  names, so it fires for the session that actually refers to the tree.
* ``scripts/surface_archived_worktrees.py`` (SessionStart): the same notices
  for worktrees archived recently, injected once per session.

The tombstone index is resolved EXACTLY as the writer resolves it
(`Path.home() / ".genesis" / "worktree-tombstones.jsonl"` in
`worktree_lifecycle.py`), not via ``GENESIS_HOME``: two resolutions could
disagree, and a reader looking in the wrong place would report nothing. The
writer is a stdlib-only script that cannot import this hook tree, so the path
and the record fields are restated here; a contract test drives the real
writer into this reader rather than trusting the two spellings to stay aligned.

Stdlib only. Every public function fails soft (empty / None) on any unreadable
input: this runs on the PreToolUse latency path of a fail-closed guard, so an
advisory that cannot be read must never become an exception there.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
from datetime import UTC, datetime
from pathlib import Path

#: The tombstone index the reaper appends one JSON record per archived
#: worktree to. Restated from `worktree_lifecycle.TOMBSTONE_INDEX`.
_INDEX_NAME = "worktree-tombstones.jsonl"

#: The recovery script, resolved from this module's location so the emitted
#: command works from any working directory, not only the repo root.
_RECOVERY_SCRIPT = Path(__file__).resolve().parent.parent / "worktree_lifecycle.py"

#: Read bound for the index. Records are appended oldest-first, so the tail is
#: the newest archives; an index past this size is read from its tail and the
#: leading partial line dropped. The bound exists because this reader runs on
#: every Bash call through the cwd guard.
_MAX_INDEX_BYTES = 16 * 1024 * 1024

#: How many archived worktrees one notice may name. Bounded so the advisory
#: stays a few lines however many paths a command mentions.
_MAX_NOTICES = 3

#: Candidate path tokens considered per command.
_MAX_TOKENS = 64

#: Characters one rendered field may carry. Paths and entry names come from
#: the tombstone file (local, but worktree names are free text), so they are
#: flattened to one line and capped before they reach the model.
_FIELD_CHARS = 240

_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_LANE = re.compile(r"\A[A-Za-z0-9_-]{1,32}\Z")
_DATE = re.compile(r"\A(\d{4}-\d{2}-\d{2})")
_LINE_COL = re.compile(r":\d+(?::\d+)?$")


def tombstone_index_path() -> Path:
    """The reaper's tombstone index, resolved as the writer resolves it."""
    return Path.home() / ".genesis" / _INDEX_NAME


def _norm(path: str, cwd: str | Path = "") -> str:
    """One spelling for a path: absolute, `~` expanded, symlinks in the
    existing prefix resolved. Applied to BOTH the recorded `original_path`
    and a candidate token, so the two compare equal when they name the same
    tree however each was spelled."""
    expanded = os.path.expanduser(path)
    if not os.path.isabs(expanded):
        expanded = os.path.join(os.fspath(cwd) or os.sep, expanded)
    return os.path.realpath(expanded)


def _read_lines(index_path: Path) -> list[str]:
    """The index's lines, tail-bounded. A missing/unreadable index is not an
    error here: it is the common state on an install that has never reaped,
    and the answer is simply "nothing archived"."""
    try:
        size = index_path.stat().st_size
        with index_path.open("rb") as fh:
            if size > _MAX_INDEX_BYTES:
                fh.seek(size - _MAX_INDEX_BYTES)
                raw = fh.read()
                # Drop the partial line the seek landed in.
                raw = raw.split(b"\n", 1)[1] if b"\n" in raw else b""
            else:
                raw = fh.read()
    except OSError:
        return []
    text = raw.decode("utf-8", "surrogateescape")
    return [line for line in text.splitlines() if line.strip()]


def archived_worktrees(index_path: Path | None = None) -> dict[str, dict]:
    """Archived worktrees that are STILL archived, keyed by normalized
    original path: ``{normalized_path: tombstone_record}``.

    Sequential, because the index is a log, not a table:

    * an archive record (no ``event``) installs its entry, and a later record
      for the same path replaces it (recovered, then archived again);
    * a ``deleted`` / ``expired`` event removes the entry it names. Those are
      the reaper's positive records that the archive is gone (`--expire-trash`
      writes `deleted` only after verifying the deletion), so offering
      ``--recover`` for one would send the session to an entry that no longer
      exists. An ``expiring`` record alone does NOT remove it: it is written
      before the deletion, which can fail;
    * a record whose original path exists again is dropped at the end: the
      tree was recovered (recovery keeps the archive, so the tombstone still
      names it), and a present tree needs no notice.

    Malformed lines and records missing the fields a notice needs are
    skipped one at a time: a single torn line must not silence every other.
    """
    path = index_path or tombstone_index_path()
    by_path: dict[str, dict] = {}
    for line in _read_lines(path):
        with contextlib.suppress(ValueError):
            row = json.loads(line)
            if not isinstance(row, dict):
                continue
            event = row.get("event")
            if event:
                if event in ("deleted", "expired"):
                    name = row.get("name")
                    if isinstance(name, str):
                        for key in [k for k, r in by_path.items() if r.get("name") == name]:
                            by_path.pop(key, None)
                continue
            original = row.get("original_path")
            if not isinstance(original, str) or not original:
                continue
            if not isinstance(row.get("name"), str) or not row.get("name"):
                continue
            by_path[_norm(original)] = row
    return {
        key: row
        for key, row in by_path.items()
        if not os.path.lexists(key)
    }


def _trashed_at(record: dict) -> datetime | None:
    raw = record.get("trashed_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def recent_archives(
    *, days: float = 30, now: datetime | None = None,
    index_path: Path | None = None,
) -> list[dict]:
    """Still-archived worktrees archived within `days`, newest first.

    Records with no parseable `trashed_at` are excluded: recency is the claim
    this list makes, and an undated record cannot support it.
    """
    now = now or datetime.now(UTC)
    out: list[tuple[datetime, dict]] = []
    for record in archived_worktrees(index_path).values():
        when = _trashed_at(record)
        if when is None:
            continue
        age = (now - when).total_seconds() / 86400
        if 0 <= age <= days:
            out.append((when, record))
    out.sort(key=lambda pair: pair[0], reverse=True)
    return [record for _, record in out]


def _separate_operators(cmd: str) -> str:
    """Space-pad unquoted shell operators so they cannot glue onto a path.

    `shlex.split` (with its default settings) treats ``wt-old;`` in
    ``cd wt-old; git status`` as one token, so the archived path is never
    matched. Padding only outside quotes (and not after a backslash) keeps a
    quoted or escaped semicolon inside a filename intact.
    """
    out: list[str] = []
    quote = ""
    escaped = False
    for ch in cmd:
        if escaped:
            out.append(ch)
            escaped = False
        elif quote:
            out.append(ch)
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"':
                escaped = True
        elif ch in "'\"":
            quote = ch
            out.append(ch)
        elif ch == "\\":
            escaped = True
            out.append(ch)
        elif ch in ";|&()<>":
            out.append(f" {ch} ")
        else:
            out.append(ch)
    return "".join(out)


def _candidate_paths(cmd: str, cwd: str | Path) -> list[str]:
    """Normalized paths a command names, in order, deduplicated.

    Quote-aware via `shlex` (the same authority the guards use for quoting),
    with a plain split as the fallback for text shlex cannot read. Unquoted
    shell operators are separated from adjacent tokens first (see
    `_separate_operators`). A token
    carrying ``=`` contributes its right-hand side too, for the
    ``--opt=<path>`` and ``VAR=<path>`` spellings. Flags are skipped; a
    ``file.py:120`` line/column suffix is stripped, since editors and grep
    name files that way and the suffix is not part of the path.
    """
    separated = _separate_operators(cmd)
    try:
        tokens = shlex.split(separated, posix=True)
    except ValueError:
        tokens = separated.split()
    out: list[str] = []
    seen: set[str] = set()
    for token in tokens[:_MAX_TOKENS]:
        raws = [token]
        if "=" in token:
            rhs = token.split("=", 1)[1]
            if rhs:
                raws.append(rhs)
        for raw in raws:
            raw = raw.strip("'\"`")
            if not raw or raw.startswith("-"):
                continue
            if "/" in raw:
                raw = _LINE_COL.sub("", raw)
            if not raw:
                continue
            normalized = _norm(raw, cwd)
            if normalized not in seen:
                seen.add(normalized)
                out.append(normalized)
    return out


def archives_for_command(
    cmd: str, cwd: str | Path, index_path: Path | None = None,
) -> list[dict]:
    """The archived worktrees `cmd` refers to: a named path equal to an
    archived worktree's original path, or inside it.

    Empty when the command names nothing archived, when the index cannot be
    read, and when the command is empty. Capped at `_MAX_NOTICES` records, in
    first-mention order.
    """
    if not cmd:
        return []
    try:
        archived = archived_worktrees(index_path)
        if not archived:
            return []
        found: list[dict] = []
        hit: set[str] = set()
        for candidate in _candidate_paths(cmd, cwd):
            for key, record in archived.items():
                if candidate == key or candidate.startswith(key + os.sep):
                    if key not in hit:
                        hit.add(key)
                        found.append(record)
                    break
            if len(found) >= _MAX_NOTICES:
                break
        return found
    except Exception:  # noqa: BLE001 -- advisory must never raise into a guard
        return []


def _one_line(value: object, limit: int = _FIELD_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    text = _CONTROL.sub(" ", value).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_notice(record: dict) -> str:
    """One notice: archived, when, why (lane, days cold), and the exact
    recovery command.

    Every clause is built only from what the record actually carries. The
    days-cold figure is the idle age the reaper recorded at archive time
    (``age_days``); archives recorded before that field existed omit the
    clause rather than inventing a number the tombstone does not hold.
    """
    path = _one_line(record.get("original_path")) or "(unknown path)"
    bits: list[str] = []
    raw_when = record.get("trashed_at")
    match = _DATE.match(raw_when) if isinstance(raw_when, str) else None
    if match:
        bits.append(f"on {match.group(1)}")
    lane = record.get("lane")
    if isinstance(lane, str) and _LANE.match(lane):
        bits.append(f"{lane} lane")
    age = record.get("age_days")
    if isinstance(age, (int, float)) and not isinstance(age, bool) and age >= 0:
        bits.append(f"{age:.0f}d cold")
    why = f" ({', '.join(bits)})" if bits else ""
    # Display sanitization (`_one_line`) is for prose fields, not for the
    # recovery argument: truncating or flattening the entry name would make
    # `--recover` fail to match. Quote the complete name losslessly instead;
    # `shlex.quote` preserves tabs/newlines and every other character when the
    # command is parsed by a shell.
    raw_name = record.get("name")
    name = raw_name if isinstance(raw_name, str) and raw_name else ""
    recovery = ""
    if name:
        recovery = (
            " Recover it with: "
            f"python3 {shlex.quote(str(_RECOVERY_SCRIPT))} --recover {shlex.quote(name)}"
        )
    return (
        f"Archived worktree: {path} was archived by the worktree reaper{why}. "
        "It is in the trash, not deleted, so the missing path is not lost "
        f"work.{recovery}"
    )


def notice_for_command(
    cmd: str, cwd: str | Path, index_path: Path | None = None,
) -> str | None:
    """The advisory text for a command's archived references, or None."""
    records = archives_for_command(cmd, cwd, index_path)
    if not records:
        return None
    return "\n".join(format_notice(record) for record in records)
