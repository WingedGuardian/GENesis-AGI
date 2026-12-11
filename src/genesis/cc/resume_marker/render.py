"""Render a session transcript into the text the done-marker judges and auditor read.

Ported unchanged from the measurement harness the go-live numbers came from: the
judges see the last 6 substantive turns (1,500 characters each, 2,500 for the
final one, head and tail kept), the auditor the last 12 (2,500 each). One change
since: live ledger rows (any status but done, absorbed or dropped) are no longer
cut to 200 characters, because the judges now weigh them instead of a veto. Any
other change here changes what was measured; the golden test in
``tests/test_cc/test_resume_marker_render.py`` pins the output byte for byte.

No database access: the caller passes the mission, origin prompt and ledger rows.
"""

from __future__ import annotations

import json
import re
from collections import deque
from datetime import datetime
from pathlib import Path

N_MSGS = 6
MSG_CHARS = 1500
AUDIT_TURNS = 12
AUDIT_MSG_CHARS = 2500
#: Ledger statuses rendered cut to 200 chars; every other row goes whole.
_CLOSED = frozenset({"done", "absorbed", "dropped"})

SKIP_USER_PREFIXES = (
    "<command-",
    "<local-command",
    "<system-reminder>",
    "Caveat:",
    "<bash-",
    "<task-notification",
    "<user-prompt-submit-hook",
)
ERROR_RE = re.compile(r"^(API Error|.*rate limit|.*usage limit|Error:)", re.I)


def _ts(d: dict) -> datetime | None:
    t = d.get("timestamp")
    if not t:
        return None
    try:
        return datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        return None


def read_transcript(
    path: str | Path, *, n_msgs: int = N_MSGS, cutoff: datetime | None = None
) -> dict:
    """Stream the transcript; return the last ``n_msgs`` substantive turns plus ending facts.

    ``cutoff`` (timezone-aware) drops every entry stamped after it, so a backtest
    sees the session as it was at its snapshot. Production passes None.
    """
    msgs: deque[dict] = deque(maxlen=600)  # raw fragments; merged into turns below
    last_asst = None  # dict(kind=text|tool_use|error, text=...)
    last_entry_kind = None
    n_after_cutoff = 0
    with open(path, "rb") as fh:
        for raw in fh:
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            typ = d.get("type")
            if typ not in ("user", "assistant") or d.get("isSidechain"):
                continue
            ts = _ts(d)
            if cutoff is not None and ts and ts > cutoff:
                n_after_cutoff += 1
                continue
            m = d.get("message") or {}
            c = m.get("content")
            blocks = (
                c
                if isinstance(c, list)
                else [{"type": "text", "text": c}]
                if isinstance(c, str)
                else []
            )
            if typ == "user":
                if d.get("isMeta") or d.get("isCompactSummary"):
                    continue
                texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
                text = "\n".join(t for t in texts if t).strip()
                if not text or text.startswith(SKIP_USER_PREFIXES):
                    continue
                msgs.append({"role": "owner", "text": text})
                last_entry_kind = "user"
            else:
                texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
                text = "\n".join(t for t in texts if t).strip()
                tools = [b.get("name") for b in blocks if b.get("type") == "tool_use"]
                if d.get("isApiErrorMessage") or (
                    text and ERROR_RE.match(text) and len(text) < 400
                ):
                    last_asst = {"kind": "error", "text": text[:300]}
                    msgs.append({"role": "assistant", "text": f"[ERROR] {text}"})
                    last_entry_kind = "assistant"
                elif tools:
                    last_asst = {"kind": "tool_use", "text": ",".join(tools)}
                    msgs.append(
                        {
                            "role": "assistant",
                            "text": (text + "\n" if text else "")
                            + f"[tool call: {', '.join(tools)}]",
                        }
                    )
                    last_entry_kind = "assistant"
                elif text:
                    last_asst = {"kind": "text", "text": text}
                    msgs.append({"role": "assistant", "text": text})
                    last_entry_kind = "assistant"
    # Collapse consecutive same-role fragments (CC splits one turn into entries).
    merged: list[dict] = []
    for m in msgs:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1]["text"] += "\n" + m["text"]
        else:
            merged.append(dict(m))
    merged = merged[-n_msgs:]  # last N substantive TURNS
    for m in merged:  # squash runs of bare tool-call markers
        m["text"] = re.sub(r"(\[tool call: [^\]]*\]\n?){3,}", "[several tool calls]\n", m["text"])
    return {
        "messages": merged,
        "last_asst": last_asst,
        "last_entry_kind": last_entry_kind,
        "entries_after_cutoff": n_after_cutoff,
    }


def session_block(
    *,
    mission: str | None,
    origin_prompt: str | None,
    ledger: list[dict],
    transcript: dict,
    msg_chars: int = MSG_CHARS,
) -> str:
    """The SESSION text a prompt's ``{session_block}`` is replaced with.

    ``ledger`` rows carry ``text`` and ``status``; ``transcript`` is
    :func:`read_transcript`'s result.
    """

    def cut(s, n):
        s = s or ""
        return s if len(s) <= n else s[:n] + " [...]"

    lines = [
        f"Mission: {cut(mission, 800) or '(none set)'}",
        f"Origin prompt: {cut(origin_prompt, 1500) or '(none recorded)'}",
        "Ledger rows (status at review time):",
    ]
    if ledger:
        # A live row goes whole: its ending can be the step the session still
        # owes. Any status but a closed one is live, including the backtest's
        # "open(at snapshot)". Row text is capped at 1000 chars when written.
        lines += [
            f"  - [{r['status']}] "
            + (cut(r["text"], 200) if r["status"] in _CLOSED else (r["text"] or ""))
            for r in ledger
        ]
    else:
        lines.append("  (none)")
    la = transcript["last_asst"]
    lines.append(
        "Very last assistant entry is a tool call: "
        f"{'yes' if la and la['kind'] == 'tool_use' else 'no'}"
    )
    lines.append(f"Very last substantive entry is from: {transcript['last_entry_kind']}")
    n = len(transcript["messages"])
    lines.append(f"Last {n} substantive turns (oldest first; long turns keep head and tail):")
    for k, m in enumerate(transcript["messages"]):
        tail = 2500 if k == n - 1 else msg_chars
        t = m["text"]
        if len(t) > tail + 300:
            t = t[:300] + "\n[... middle omitted ...]\n" + t[-tail:]
        lines.append(f"--- {m['role'].upper()} ---\n{t}")
    return "\n".join(lines)


def audit_block(
    path: str | Path,
    *,
    mission: str | None,
    origin_prompt: str | None,
    ledger: list[dict],
    cutoff: datetime | None = None,
) -> str:
    """The auditor's wider excerpt: the last 12 turns, 2,500 characters for each."""
    return session_block(
        mission=mission,
        origin_prompt=origin_prompt,
        ledger=ledger,
        transcript=read_transcript(path, n_msgs=AUDIT_TURNS, cutoff=cutoff),
        msg_chars=AUDIT_MSG_CHARS,
    )
