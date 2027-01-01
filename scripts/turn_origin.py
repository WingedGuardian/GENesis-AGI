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
message or a slash-command wrapper is labelled ``not the owner (...)``; a
side-agent note the owner forwarded with lines of their own under it is
theirs (the lines are found by ``genesis.memory.turn_kind.owner_text``).
Read-only; the transcript format is Claude Code's and undocumented, so a
record that may start a turn but cannot be read answers unknown, which parks,
never an earlier turn's origin.
"""

from __future__ import annotations

import argparse
import functools
import importlib.util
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
# Under a forwarded note, any of these means the text is not only the owner's typing.
_WRAPPER_TAGS = (
    "Here is a note offered by a side agent",
    "<task-notification",
    "<cross-session-message",
    "<command-",
    "<local-command-",
    "<system-reminder",
    "[Cross-session ",
)


@dataclass(frozen=True)
class Turn:
    label: str
    preview: str = ""


def _text(content) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return None


@functools.lru_cache(maxsize=1)
def _owner_text_reader():
    """A reader of the lines the owner typed under a forwarded side-agent
    note, built from genesis.memory.turn_kind (the module the prompt buffer
    uses), loaded from its file so this script needs no installed package.
    None when it cannot be loaded."""
    path = Path(__file__).resolve().parents[1] / "src" / "genesis" / "memory" / "turn_kind.py"
    try:
        spec = importlib.util.spec_from_file_location("_turn_kind", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        classify, owner_text = module.classify_turn, module.owner_text
    except Exception:  # noqa: BLE001 - a reader that cannot load parks, never crashes
        return None

    def typed_lines(text: str) -> str:
        # Only a well-formed note counts, and only typed text under it: a
        # harness reminder or another wrapper below the quote is not the owner.
        if classify(text) != "side_agent_note":
            return ""
        lines = owner_text(text)
        if not lines or classify(lines) != "human":
            return ""
        return "" if any(tag in lines for tag in _WRAPPER_TAGS) else lines

    return typed_lines


def _typed_under_note(text: str) -> str:
    """The lines the owner typed under a forwarded side-agent note; "" when
    there are none or the reader cannot run, so the note parks."""
    reader = _owner_text_reader()
    if reader is None:
        return ""
    try:
        return reader(text) or ""
    except Exception:  # noqa: BLE001
        return ""


def _not_owner(text: str) -> str | None:
    head = text.lstrip()
    kind = next((kind for prefix, kind in _NOT_OWNER if head.startswith(prefix)), None)
    if kind == "side-agent note" and _typed_under_note(text):
        return None
    return kind


def describe(path: Path) -> Turn:
    """The current turn's label: the newest turn-start record, then any message
    the owner typed after it. A record that may start a turn but cannot be
    read ends the answer at unknown, never at an older turn."""
    starter: tuple[str, str | None] | None = None
    typed_after = ""
    try:
        with path.open("rb") as handle:
            for raw in handle:
                has_origin = b'"turnOrigin"' in raw
                # A prompt without the origin field is a user record that is not
                # a tool result; tool results carry the "tool_use_id" key.
                maybe_prompt = b'"user"' in raw and b'"tool_use_id"' not in raw
                if not (has_origin or maybe_prompt or b"queued_command" in raw):
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    if has_origin or maybe_prompt:
                        starter, typed_after = ("", None), ""
                    continue
                # A subagent's records, and the summary a compaction writes in the
                # middle of a turn, do not start a turn.
                if (
                    not isinstance(rec, dict)
                    or rec.get("isSidechain")
                    or rec.get("isCompactSummary")
                ):
                    continue
                if rec.get("type") == "user":
                    # Skill bodies and other meta text without an origin follow the
                    # record that started their turn; meta records with an origin
                    # (peer messages, timed wakes) do start one.
                    if "turnOrigin" not in rec and (rec.get("isMeta") or not maybe_prompt):
                        continue
                    origin = rec.get("turnOrigin")
                    message = rec.get("message")
                    starter = (
                        origin if isinstance(origin, str) else "",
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
    # A typed turn's text is what the wrapper checks read, so it must be readable.
    if not origin or (origin == "human" and text is None):
        return Turn("unknown (a turn-start record it cannot read)")
    label = _LABELS.get(origin, origin)
    if origin == "human":
        kind = _not_owner(text)
        if kind:
            label = f"not the owner ({kind})"
    return Turn(label, text or "")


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
