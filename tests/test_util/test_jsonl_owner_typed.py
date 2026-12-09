"""Which transcript records are the owner speaking (#5357).

Claude Code writes many records as ``type: user`` that the owner never typed:
task notifications, peer messages, compaction summaries, meta caveats. Record
shapes below follow what Claude Code writes (2.1.17x onwards), with made-up text.
"""

from __future__ import annotations

import json

import pytest

from genesis.util.jsonl import (
    _parse_transcript_line,
    format_chunk_for_extraction,
    owner_typed,
    read_transcript_delta,
    read_transcript_messages,
)


def _user(text, **marks):
    return {"type": "user", "message": {"role": "user", "content": text}, **marks}


TYPED = _user("never page me on sunday", promptSource="typed", origin={"kind": "human"})
QUEUED = _user("also skip the digest", promptSource="queued", origin={"kind": "human"})
TYPED_NO_ORIGIN = _user("an older typed turn", promptSource="typed")  # ~2.1.17x
NOTIFICATION = _user(
    "<task-notification>done</task-notification>",
    promptSource="system",
    origin={"kind": "task-notification"},
)
PEER = _user("a message from another session", promptSource="system", origin={"kind": "peer"})
CONTINUATION = _user("continue", promptSource="system", origin={"kind": "auto-continuation"})
SDK = _user("a message sent from Telegram", promptSource="sdk")
SUGGESTION = _user("run the tests", promptSource="suggestion_accepted", origin={"kind": "human"})
SYSTEM_NO_ORIGIN = _user("system text", promptSource="system")
SUMMARY = _user(
    "This session is being continued from a previous conversation...",
    isCompactSummary=True,
    isVisibleInTranscriptOnly=True,
)
META = _user("<local-command-caveat>Caveat...</local-command-caveat>", isMeta=True)
SLASH = _user("<command-name>/model</command-name>")
LEGACY = _user("a turn from a transcript older than the marks")
HUMAN_WITH_IMAGE = {
    "type": "user",
    "promptSource": "typed",
    "origin": {"kind": "human"},
    "message": {"content": [{"type": "text", "text": "what is this?"}, {"type": "image"}]},
}
ASSISTANT = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}}


@pytest.mark.parametrize(
    ("record", "typed", "role"),
    [
        (TYPED, True, "user"),
        (QUEUED, True, "user"),
        (TYPED_NO_ORIGIN, True, "user"),
        (HUMAN_WITH_IMAGE, True, "user"),
        (NOTIFICATION, False, "context"),
        (PEER, False, "context"),
        (CONTINUATION, False, "context"),
        # A headless turn (how Telegram messages arrive) and an accepted
        # suggestion speak for the user, but are not typed at a terminal.
        (SDK, False, "user"),
        (SUGGESTION, False, "user"),
        (SYSTEM_NO_ORIGIN, False, "context"),
        (SUMMARY, False, "context"),
        (META, False, "context"),
        # Unmarked records keep the old label: the owner's slash commands, and
        # every record of a transcript older than the marks.
        (SLASH, False, "user"),
        (LEGACY, False, "user"),
        (ASSISTANT, False, "assistant"),
    ],
)
def test_owner_typed_and_role(record, typed, role):
    msg = _parse_transcript_line(json.dumps(record), 0)
    assert msg is not None
    assert (msg.owner_typed, msg.role) == (typed, role)
    assert owner_typed(record) is typed


def test_a_human_origin_needs_a_typed_prompt_source():
    assert not owner_typed(_user("x", origin={"kind": "human"}))
    assert not owner_typed(_user("x", promptSource="typed", origin="human"))


def test_extraction_labels_context_apart_from_the_user():
    msgs = [
        _parse_transcript_line(json.dumps(r), n)
        for n, r in enumerate([TYPED, SUMMARY, NOTIFICATION, ASSISTANT])
    ]
    text = format_chunk_for_extraction(msgs)
    labels = [part.split(":", 1)[0] for part in text.split("\n\n---\n\n")]
    assert labels == ["USER", "CONTEXT", "CONTEXT", "GENESIS"]


def test_both_readers_agree(tmp_path):
    records = [TYPED, SUMMARY, NOTIFICATION, ASSISTANT, LEGACY, SDK]
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    text_mode = read_transcript_messages(path)
    byte_mode = read_transcript_delta(path).messages
    shape = [(m.role, m.owner_typed, m.text) for m in text_mode]
    assert shape == [(m.role, m.owner_typed, m.text) for m in byte_mode]
    assert [m.owner_typed for m in text_mode] == [True, False, False, False, False, False]
    assert [m.role for m in text_mode] == [
        "user",
        "context",
        "context",
        "assistant",
        "user",
        "user",
    ]


@pytest.mark.parametrize(
    "content",
    [
        "\n    pasted_code()\n\nwhy?  \n",
        [{"type": "text", "text": "\n    pasted_code()\n\nwhy?  \n"}],
    ],
)
def test_a_first_line_keeps_its_indentation(content):
    # Indentation can make the line Markdown code; correction capture reads it.
    record = {"type": "user", "message": {"role": "user", "content": content}}
    assert _parse_transcript_line(json.dumps(record), 1).text == "    pasted_code()\n\nwhy?"
