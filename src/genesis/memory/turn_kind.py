"""Which kind of turn a UserPromptSubmit prompt is.

Claude Code fires the prompt hook for the owner's own prompts and also for
text the harness submits on its own: background-task notifications, messages
from peer sessions, harness reminders, the usage-limit continuation. The hook
input has no field saying which (hooks reference, read 2026-12-25), so the
prompt text is the only evidence. Measured over 10,873 proactive recalls on one
install (October to December 2026), every prompt opened with one of the forms
below or was the owner's own text.

Only ``task_notification`` changes behaviour (prompt-time recall is skipped for
it), so it alone is judged on the WHOLE prompt: one or more complete
``<task-notification>`` blocks, each optionally followed by complete
``<system-reminder>`` blocks, and nothing else but whitespace. Anything else,
including a typed prompt that starts with the tag, reads as ``human``. The
other kinds only label and record a turn, so their opening is enough.

STDLIB-ONLY and import-light: the prompt hook imports this on every prompt.
"""

from __future__ import annotations

KINDS = (
    "human",
    "side_agent_note",
    "task_notification",
    "peer_message",
    "auto_continuation",
    "harness",
)

_NOTIFICATION = ("<task-notification>", "</task-notification>")
_REMINDER = ("<system-reminder>", "</system-reminder>")
_PEER_OPEN = "<cross-session-message"
# Today's harness-envelope prefixes, plus the harness's own cross-session notices.
_HARNESS_PREFIXES = (
    "<system-reminder>",
    "<local-command-",
    "<command-",  # name, message, args, flag, and any future <command-*> variant
    "[Cross-session ",  # "[Cross-session idle notice]", "[Cross-session delivery notice]"
)
_SIDE_AGENT_NOTE = "Here is a note offered by a side agent:"
_AUTO_CONTINUATION = "Your claude.ai usage limit has reset"

_NAME_ATTR = ' from-name="'
_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
_NAME_MAX = 40
_UNNAMED_PEER = "another session"

#: str.find, named so a test can count the searches (the walk must stay linear).
_find = str.find


def _whole_notification(text: str) -> bool:
    """True when ``text`` (leading whitespace already stripped) is only
    notification blocks, each optionally followed by reminder blocks.

    Each search starts where the previous block ended and either consumes what
    it scanned or ends the walk, so the work is linear in the prompt's length.
    """
    pos, n = 0, len(text)
    seen_notification = False
    while True:
        while pos < n and text[pos].isspace():
            pos += 1
        if pos == n:
            return seen_notification
        if text.startswith(_NOTIFICATION[0], pos):
            opening, closing = _NOTIFICATION
            seen_notification = True
        elif seen_notification and text.startswith(_REMINDER[0], pos):
            opening, closing = _REMINDER
        else:
            return False
        end = _find(text, closing, pos + len(opening))
        if end < 0:
            return False
        pos = end + len(closing)


def classify_turn(prompt: str) -> str:
    """The kind of turn ``prompt`` is; one of :data:`KINDS`."""
    text = prompt.lstrip()
    if text.startswith(_NOTIFICATION[0]):
        return "task_notification" if _whole_notification(text) else "human"
    if text.startswith(_PEER_OPEN):
        return "peer_message"
    if text.startswith(_HARNESS_PREFIXES):
        return "harness"
    if text.startswith(_SIDE_AGENT_NOTE):
        return "side_agent_note"
    if text.startswith(_AUTO_CONTINUATION):
        return "auto_continuation"
    return "human"


_PEER_CLOSE = "</cross-session-message>"


def peer_body(prompt: str) -> str:
    """A peer message's text without its wrapper: what follows the opening tag's
    first ``>``, up to the closing tag when there is one. A prompt that is not a
    peer message, or whose opening tag never closes, is returned unchanged.

    The wrapper's attributes (a socket path, the sender's name and mode) are not
    what the peer wrote, so a keyword search over them matches the wrapper.
    """
    text = prompt.lstrip()
    end = text.find(">")
    if not text.startswith(_PEER_OPEN) or end < 0:
        return prompt
    body = text[end + 1 :]
    close = body.rfind(_PEER_CLOSE)
    return body[:close] if close >= 0 else body


def peer_name(prompt: str) -> str:
    """The sending session's name from a peer message's opening tag.

    Read only inside the opening tag (up to its first ``>``), and kept only when
    it is 1 to 40 characters of letters, digits, ``.``, ``_`` or ``-``, because it
    is printed into the session's context. Anything else gives "another session".
    """
    text = prompt.lstrip()
    end = text.find(">")
    if not text.startswith(_PEER_OPEN) or end < 0:
        return _UNNAMED_PEER
    head = text[:end]
    start = head.find(_NAME_ATTR)
    if start < 0:
        return _UNNAMED_PEER
    start += len(_NAME_ATTR)
    stop = head.find('"', start)
    name = head[start:stop] if stop >= 0 else ""
    if 0 < len(name) <= _NAME_MAX and all(c in _NAME_CHARS for c in name):
        return name
    return _UNNAMED_PEER
