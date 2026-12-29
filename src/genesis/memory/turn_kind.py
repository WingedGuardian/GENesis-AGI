"""Which kind of turn a UserPromptSubmit prompt is.

Claude Code fires the prompt hook for the owner's own prompts and also for
text the harness submits on its own: background-task notifications, messages
from peer sessions, harness reminders, the usage-limit continuation. The hook
input has no field saying which (hooks reference, read 2026-12-25), so the
prompt text is the only evidence. Measured over 10,873 proactive recalls on one
install (October to December 2026), every prompt opened with one of the forms
below or was the owner's own text.

A kind that changes what recall does (:data:`WHOLE_PROMPT_KINDS`: recall is
skipped for a ``task_notification``, and a ``peer_message``'s keywords come
from its body) is judged on the WHOLE prompt: one or more complete blocks of
that kind, each optionally followed by complete ``<system-reminder>`` blocks,
and nothing else but whitespace. Anything else, including the owner's text
before or after such a block, reads as ``human``, so the owner's words always
reach recall. The other kinds only label a turn (and ``harness`` also skips
its trail pivot and ambient fold), so their opening is enough.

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

#: Kinds whose recall behaviour differs, so they are judged on the whole prompt.
WHOLE_PROMPT_KINDS = frozenset({"task_notification", "peer_message"})

# (opening, closing). An opening without its ">" takes attributes: its name must
# be followed by whitespace or ">", and the tag ends at the first ">" after it.
_NOTIFICATION = ("<task-notification>", "</task-notification>")
_PEER = ("<cross-session-message", "</cross-session-message>")
_REMINDER = ("<system-reminder>", "</system-reminder>")
_PEER_OPEN = _PEER[0]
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


def _whole_blocks(text: str, block: tuple[str, str]) -> list[str] | None:
    """The bodies of ``block`` when ``text`` (leading whitespace already
    stripped) is only such blocks, each optionally followed by reminder blocks;
    None when anything else is there or a block never closes.

    Each search starts where the previous one ended and either consumes what it
    scanned or ends the walk, so the work is linear in the prompt's length.
    """
    pos, n = 0, len(text)
    bodies: list[str] = []
    while True:
        while pos < n and text[pos].isspace():
            pos += 1
        if pos == n:
            return bodies or None
        if text.startswith(block[0], pos):
            opening, closing, keep = block[0], block[1], True
        elif bodies and text.startswith(_REMINDER[0], pos):
            opening, closing, keep = _REMINDER[0], _REMINDER[1], False
        else:
            return None
        start = pos + len(opening)
        if not opening.endswith(">"):
            # The tag's name ends here: a longer name is some other tag.
            if start >= n or not (text[start] == ">" or text[start].isspace()):
                return None
            gt = _find(text, ">", start)
            if gt < 0:
                return None
            start = gt + 1
        end = _find(text, closing, start)
        if end < 0:
            return None
        if keep:
            bodies.append(text[start:end])
        pos = end + len(closing)


def classify_turn(prompt: str) -> str:
    """The kind of turn ``prompt`` is; one of :data:`KINDS`."""
    text = prompt.lstrip()
    if text.startswith(_NOTIFICATION[0]):
        return "task_notification" if _whole_blocks(text, _NOTIFICATION) is not None else "human"
    if text.startswith(_PEER_OPEN):
        return "peer_message" if _whole_blocks(text, _PEER) is not None else "human"
    if text.startswith(_HARNESS_PREFIXES):
        return "harness"
    if text.startswith(_SIDE_AGENT_NOTE):
        return "side_agent_note"
    if text.startswith(_AUTO_CONTINUATION):
        return "auto_continuation"
    return "human"


def peer_body(prompt: str) -> str:
    """A peer message's text without its wrappers: the body of each peer block,
    joined by newlines. A prompt that is not wholly peer blocks (see
    :func:`classify_turn`) is returned unchanged.

    The wrapper's attributes (a socket path, the sender's name and mode) are not
    what the peer wrote, so a keyword search over them matches the wrapper.
    """
    bodies = _whole_blocks(prompt.lstrip(), _PEER)
    return prompt if bodies is None else "\n".join(bodies)


def owner_text(prompt: str) -> str:
    """The part of ``prompt`` the owner wrote; "" when none of it is theirs.

    A ``human`` turn is returned whole (it may hold a wrapper or a peer block
    beside the owner's words: see :func:`classify_turn`). A forwarded side-agent
    note gives the lines typed under it: what follows its last quoted line,
    each line stripped, blank ones dropped. The harness quotes every line of a
    note and joins them with "\\n", so the split is on "\\n" alone: another
    separator (U+2028, a form feed) sits inside a quoted line. A note with no
    quoted line gives "". Known limit: a typed line that itself starts with
    ``>`` reads as the note's, so it and anything typed before it are left out
    (text is lost, never note text stored). Every other kind gives "", harness
    lines included: none of 10,873 prompt-time recalls recorded on one install
    (October to December 2026) was fired by a prompt opening with a harness
    tag, so text after one is not looked for.
    """
    kind = classify_turn(prompt)
    if kind == "human":
        return prompt
    if kind != "side_agent_note":
        return ""
    lines = prompt.split("\n")
    quoted = [i for i, line in enumerate(lines) if line.lstrip().startswith(">")]
    if not quoted:
        return ""
    typed = (line.strip() for line in lines[quoted[-1] + 1 :])
    return "\n".join(line for line in typed if line)


def peer_name(prompt: str) -> str:
    """The sending session's name from a peer message's opening tag.

    Read only inside the opening tag (up to its first ``>``), and kept only when
    it is 1 to 40 characters of letters, digits, ``.``, ``_`` or ``-``, because it
    is printed into the session's context. Anything else gives "another session".
    Call it only for a prompt :func:`classify_turn` calls ``peer_message``: it does
    not check the tag's boundary or closing itself.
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
