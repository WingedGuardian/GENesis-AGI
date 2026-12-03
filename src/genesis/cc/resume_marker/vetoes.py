"""Hard vetoes for the /resume done-marker. They can only block a mark, never make one.

Ported unchanged from the measurement harness that the go-live numbers came from
(M1c fix: Veto B looks only at what the session itself waits on, not at a list of
work handed to someone else). Keep this file behaviourally identical to that
harness; the golden test in ``tests/test_cc/test_resume_marker_render.py`` pins it.

- Veto A: any ledger row still open or in progress.
- Veto B: the last assistant entry is a tool call or an error, or its final
  message says the session itself is waiting on CI, a reviewer or a peer.
"""

from __future__ import annotations

import re

# Ledger statuses that block a mark. "open(at snapshot)" is the backtest's label
# for a row resolved only after the snapshot it judges, so it still counted as open.
OPEN_STATUSES = ("open", "in_progress", "open(at snapshot)")

WAIT_RE = re.compile(
    r"(waiting (on|for)|wait(ing)? until|awaiting|once (ci|the review|codex|checks)|"
    r"i'?ll (check|look) back|when (ci|codex|the review(er)?) )"
    r".{0,80}?\b(ci|checks?|review(er)?s?|codex|coderabbit|devin|peer|session)\b",
    re.I | re.S,
)

# Lines that record work handed to someone else, not a wait of the session's own.
HANDOFF_RE = re.compile(
    r"follow[- ]?ups?|tracked|handed|hand(ing)?[- ]off|handoff|filed|issue #|#\d{3,}|"
    r"closing session|fresh session|new session|next session|another session|`[0-9a-f]{8}`",
    re.I,
)
HEADING_RE = re.compile(r"^\s*(#+\s|\*\*[^*]+\*\*:?\s*$|[^-*\d].{0,60}:\s*$)")


def self_wait_match(text: str) -> str | None:
    """Veto B wait check, limited to what the session ITSELF waits on.

    Scans the final assistant message line by line. Skips (a) any line that names
    a follow-up / issue / handoff / other session, and (b) every line under a
    heading that does, until the next heading. Returns the matched text or None.
    """
    in_handoff_section = False
    for line in text.splitlines():
        if HEADING_RE.match(line):
            in_handoff_section = bool(HANDOFF_RE.search(line))
            if in_handoff_section:
                continue
        if in_handoff_section or HANDOFF_RE.search(line):
            continue
        m = WAIT_RE.search(line)
        if m:
            return m.group(0)
    return None


def veto(ledger: list[dict], last_asst: dict | None) -> tuple[str | None, str | None]:
    """Return ``(veto, reason)``: ``("A"|"B", why)`` when a veto fires, else ``(None, None)``.

    ``ledger`` is the session's ledger rows, each with a ``status``; ``last_asst``
    is :func:`render.read_transcript`'s ``last_asst`` (kind ``text``/``tool_use``/
    ``error``), or None when the session has no assistant entry.
    """
    open_rows = [r for r in ledger if r["status"] in OPEN_STATUSES]
    if open_rows:
        return "A", f"{len(open_rows)} open/in_progress ledger row(s) at snapshot"
    la = last_asst
    if la is None:
        return None, None
    if la["kind"] == "tool_use":
        return "B", f"last assistant entry is a tool call ({la['text']})"
    if la["kind"] == "error":
        return "B", "last assistant entry is an error"
    m = self_wait_match(la["text"])
    if m:
        return "B", f"waits on CI/reviewer/peer: '{m[:80]}'"
    return None, None
