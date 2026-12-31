#!/usr/bin/env python3
"""Say who started the current turn of this Claude Code session.

A closing session parks its questions for the owner and asks them only at the
start of a reply to a message the owner typed (closing-session, "Working the
queue", step 5). A timed wake re-sends the loop's stored prompt as an ordinary
message, so the text alone cannot tell a wake from the owner typing the same
word. Claude Code records the difference in the session transcript: the record
that starts a turn carries ``turnOrigin`` (``human``, ``scheduled``, ``peer``,
``task_notification``, ...), and a message typed while the turn runs is a
``queued_command`` attachment with ``origin.kind == "human"``.

The record that starts a turn is written after the UserPromptSubmit hooks run
and before the turn's first tool call, so this script is run by the session
(as a tool call), never from a prompt hook.

Prints one line, ``turn: <label> | "<first 60 characters>"``, and exits 0; on
anything it cannot read it prints ``turn: unknown (<reason>)`` and exits 2. A
session treats only ``typed`` and ``typed (mid-turn)`` as the owner. A
``human`` record whose text is a side-agent note, a notification, a peer
message or a slash-command wrapper is labelled ``not the owner (...)``.
Read-only; the transcript format is Claude Code's and undocumented, so an
unexpected shape reads as unknown, which parks.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

_LABELS = {
    "human": "typed",
    "scheduled": "timed wake",
    "peer": "peer",
    "task_notification": "notification",
}
# Text that arrives on a human-origin record but is not the owner's own message.
_NOT_OWNER = (
    ("Here is a note offered by a side agent", "side-agent note"),
    ("<task-notification", "notification"),
    ("<cross-session-message", "peer"),
    ("<command-", "command"),
)


@dataclass(frozen=True)
class Turn:
    label: str
    preview: str = ""


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _not_owner(text: str) -> str | None:
    head = text.lstrip()
    return next((kind for prefix, kind in _NOT_OWNER if head.startswith(prefix)), None)


def describe(path: Path) -> Turn:
    """The current turn's label: the newest turn-start record, then any message
    the owner typed after it."""
    starter: tuple[str, str] | None = None
    typed_after = ""
    try:
        with path.open("rb") as handle:
            for raw in handle:
                if b'"turnOrigin"' not in raw and b"queued_command" not in raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                # A subagent's records, and the summary a compaction writes in the
                # middle of a turn, do not start a turn.
                if (
                    not isinstance(rec, dict)
                    or rec.get("isSidechain")
                    or rec.get("isCompactSummary")
                ):
                    continue
                origin = rec.get("turnOrigin")
                if rec.get("type") == "user" and isinstance(origin, str):
                    message = rec.get("message")
                    starter = (
                        origin,
                        _text(message.get("content") if isinstance(message, dict) else None),
                    )
                    typed_after = ""
                    continue
                att = rec.get("attachment")
                if starter and isinstance(att, dict) and att.get("type") == "queued_command":
                    src = att.get("origin")
                    text = _text(att.get("prompt"))
                    if (
                        isinstance(src, dict)
                        and src.get("kind") == "human"
                        and text
                        and not _not_owner(text)
                    ):
                        typed_after = text
    except OSError as exc:
        return Turn(f"unknown ({exc.__class__.__name__})")
    if starter is None:
        return Turn("unknown (no turn-start record)")
    origin, text = starter
    if typed_after:
        return Turn("typed (mid-turn)", typed_after)
    label = _LABELS.get(origin, origin)
    if origin == "human":
        kind = _not_owner(text)
        if kind:
            label = f"not the owner ({kind})"
    return Turn(label, text)


def find_transcript(session_id: str, config_dir: Path) -> Path | None:
    """This session's transcript: ``<config>/projects/*/<session>.jsonl``, the
    newest when the session id appears under more than one project."""
    try:
        found = [p for p in (config_dir / "projects").glob(f"*/{session_id}.jsonl") if p.is_file()]
        return max(found, key=lambda p: p.stat().st_mtime) if found else None
    except OSError:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument(
        "--transcript", type=Path, help="transcript file (default: found by session id)"
    )
    parser.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID", ""))
    args = parser.parse_args(argv)
    path = args.transcript
    if path is None:
        if not args.session:
            print("turn: unknown (no session id)")
            return 2
        config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        path = find_transcript(args.session, config)
        if path is None:
            print("turn: unknown (transcript not found)")
            return 2
    turn = describe(path)
    if turn.label.startswith("unknown"):
        print(f"turn: {turn.label}")
        return 2
    preview = " ".join(turn.preview.split())[:60]
    print(f'turn: {turn.label} | "{preview}"')
    return 0


if __name__ == "__main__":
    sys.exit(main())
