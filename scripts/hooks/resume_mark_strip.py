#!/usr/bin/env python3
"""SessionEnd: take the done-marker's "✓ " off a session the owner came back to.

The morning done-marker sweep (#5152) marks a finished interactive session by
appending a ``custom-title`` entry "✓ <title>" to its transcript; the /resume
picker shows customTitle over the automatic title. When the owner resumes a
marked session and works in it, the session is no longer finished, so the
✓ has to come off.

It can only come off at exit. MEASURED on Claude Code 2.1.299: a resumed
session holds its custom title in memory and re-appends it after every turn
and around /compact, so a strip written while the session is open is
overwritten within a turn; a title written while it is closed is the one the
next resume loads. /clear starts a new session whose transcript begins with a
copy of the ✓ title, so the child is stripped by its own exit the same way.

Rule: the transcript's latest custom-title starts with "✓ " and the owner typed
at least one prompt after the start of that run of ✓ titles (Claude Code
re-appends the title each turn, so "after the latest ✓ entry" would miss every
turn). Then append the same title without the ✓. A resume that ends with no
typed prompt keeps the ✓. The morning sweep re-checks with this same rule, so a
crash or a missed SessionEnd is caught the next morning.

Contract: never prints, always exits 0, appends one line with one write and
never creates or rewrites a file. Dispatched sessions are skipped.
"""

from __future__ import annotations

import contextlib
import json
import mmap
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

MARK = "✓ "


def stripped_title(entries) -> str | None:
    """The title to write back without the mark, or None to leave the file alone."""
    from genesis.session_awareness.transcript import typed_prompt_text

    title, active = None, False
    for entry in entries:
        if entry.get("type") == "custom-title":
            value = entry.get("customTitle") or ""
            if value.startswith(MARK):
                if title is None:
                    active = False  # the start of a run of ✓ titles
                title = value
            else:
                title, active = None, False
        elif title is not None and not active and typed_prompt_text(entry):
            active = True
    if title is None or not active:
        return None
    return title[len(MARK) :].strip() or None


def title_line(title: str, session_id: str) -> str:
    """The one custom-title line the marker writes, for marking and stripping alike.

    ``type`` comes first and the JSON is compact, which is the form Claude Code
    writes and the form :func:`_last_title_marked`'s line-prefix check reads.
    The marking sweep must write through this function too, or the strip stops
    seeing its marks.
    """
    entry = {"type": "custom-title", "customTitle": title, "sessionId": session_id}
    return json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"


_TITLE = b'"custom-title"'
# Key and value bytes as JSON writes them, with any spacing. Typed prompt text
# can never contain them unescaped: JSON puts a backslash before every quote
# inside a string, so a prompt quoting either pattern does not match.
_USER = re.compile(rb'"type"\s*:\s*"user"')
_TOOL_RESULT = re.compile(rb'"type"\s*:\s*"tool_result"')


# How far back from the end the SessionEnd hook looks for a title line. A
# resumed session re-writes its title every turn, so a marked session that was
# used has one within its last turn. Measured on a live install (2026-12-03,
# the last 16 MB of each transcript, 21 with a title line there): the last title
# sat at most 30 KB from the end, and 342 gaps between consecutive title lines
# had a median of 42 KB, p99 2.3 MB and a maximum of 5.5 MB. Without a bound,
# an unmarked transcript (nearly every exit) was read whole: a cold 22.6 MB one
# took 12 s, and Claude Code holds the exit until SessionEnd hooks finish (up
# to the largest hook `timeout`, 30 s in this repo's settings). A caller with no
# exit to hold (the morning sweep's backstop) calls strip() without a window and
# reads it all.
_TITLE_WINDOW = 8 * 1024 * 1024


def _last_title_marked(data, window: int | None = None) -> bool:
    """Whether the file's last custom-title entry starts with the mark: a byte
    search from the end, so an unmarked session costs no parse. ``window`` bounds
    the search to that many bytes from the end; None searches the whole file."""
    end = len(data)
    floor = 0 if window is None else max(0, end - window)
    while (at := data.rfind(_TITLE, floor, end)) >= 0:
        start, stop = data.rfind(b"\n", 0, at) + 1, data.find(b"\n", at)
        end = start  # next search: the lines before this one
        # A title entry is a short line that opens with its type; a message that
        # merely mentions the word is skipped without parsing (one such line can
        # be megabytes, and a session about titles has many).
        if not data[start : start + 32].replace(b" ", b"").startswith(b'{"type":"custom-title"'):
            continue
        try:
            entry = json.loads(data[start : stop if stop >= 0 else len(data)])
        except (ValueError, UnicodeDecodeError):
            continue
        # A message that merely mentions the word is not a title entry.
        if isinstance(entry, dict) and entry.get("type") == "custom-title":
            return str(entry.get("customTitle") or "").startswith(MARK)
    return False


def stripped_title_backward(entries_newest_first) -> str | None:
    """:func:`stripped_title`'s rule read from the end of the file, so it stops
    as soon as the answer is known.

    After a resume with typing, the owner's prompt sits just before Claude
    Code's latest re-append of the ✓ title, so the answer comes within the last
    entries. Only a resume without typing reads back to the start of the ✓ run,
    and if that outlasts the SessionEnd budget, the outcome is the same: no strip.
    """
    from genesis.session_awareness.transcript import typed_prompt_text

    latest, prompt_after = None, False
    for entry in entries_newest_first:
        if entry.get("type") == "custom-title":
            value = entry.get("customTitle") or ""
            if not value.startswith(MARK):
                return None  # the run started after this title; no prompt inside it
            if latest is None:
                latest = value
            if prompt_after:
                return latest[len(MARK) :].strip() or None
        elif not prompt_after and typed_prompt_text(entry):
            prompt_after = True  # typed after the next ✓ title back, so inside the run
    return None


def _relevant(raw) -> bool:
    # Titles, and user entries that are not tool results. Assistant and tool
    # output, most of a transcript's bytes, is never parsed. Skipping a line can
    # only keep a ✓, never remove one wrongly.
    return _TITLE in raw or (_USER.search(raw) is not None and _TOOL_RESULT.search(raw) is None)


def _entries_newest_first(data):
    end = len(data)
    while end > 0:
        start = data.rfind(b"\n", 0, end - 1) + 1
        raw = data[start:end]
        end = start
        if not _relevant(raw):
            continue
        try:
            entry = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(entry, dict):
            yield entry


def strip(path: Path, session_id: str, window: int | None = None) -> bool:
    """Append the unmarked title when the rule holds. True when it wrote.

    ``window`` bounds the search for the last title (see :data:`_TITLE_WINDOW`);
    the SessionEnd hook passes it, a caller with no time budget does not."""
    with path.open("rb") as handle:
        if path.stat().st_size == 0:
            return False
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            if not _last_title_marked(data, window):
                return False
            title = stripped_title_backward(_entries_newest_first(data))
    if title is None:
        return False
    line = title_line(title, session_id)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND)  # never O_CREAT
    try:
        os.write(descriptor, line.encode())
    finally:
        os.close(descriptor)
    return True


def main() -> None:
    if os.environ.get("GENESIS_CC_SESSION") == "1":
        return
    payload = json.loads(sys.stdin.read() or "{}")
    transcript, session_id = payload.get("transcript_path"), payload.get("session_id")
    if not transcript or not session_id:
        return
    path = Path(transcript)
    if path.is_file():
        strip(path, session_id, _TITLE_WINDOW)


if __name__ == "__main__":
    # Exit 0 on every path, nothing on stdout: a failed strip leaves the ✓,
    # which the morning sweep re-checks. One stderr line names the failure
    # (Claude Code shows SessionEnd stderr only in debug output).
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        with contextlib.suppress(Exception):
            sys.stderr.write(f"resume_mark_strip: {type(exc).__name__}: {exc}\n")
