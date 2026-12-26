"""Turn-kind classification of UserPromptSubmit prompts (genesis.memory.turn_kind)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from genesis.memory import turn_kind
from genesis.memory.turn_kind import KINDS, classify_turn, peer_body, peer_name

_REPO = Path(__file__).resolve().parents[2]

_NOTE = (
    "<task-notification>\n<task-id>b1c2d3</task-id>\n<status>completed</status>\n"
    "<summary>Background command finished</summary>\n</task-notification>"
)
_REMINDER = "<system-reminder>\nA harness reminder.\n</system-reminder>"
_PEER = (
    '<cross-session-message from="uds:/run/x.sock" from-name="build-7" from-mode="bypass">'
    "please look at the failing test</cross-session-message>"
)


@pytest.mark.parametrize(
    ("prompt", "kind"),
    [
        (_NOTE, "task_notification"),
        (_NOTE + "\n" + _NOTE, "task_notification"),
        (_NOTE + "\n" + _REMINDER, "task_notification"),
        (_NOTE + "\n" + _REMINDER + "\n" + _NOTE, "task_notification"),
        ("\n  " + _NOTE + "\n\n", "task_notification"),
        ("<task-notification></task-notification>", "task_notification"),
        # Anything other than whole blocks is the owner's text, and gets recall.
        (_NOTE + "\nand also fix the build please", "human"),
        ("fix this first\n" + _NOTE, "human"),
        ("<task-notification> what does this tag do?", "human"),
        (_NOTE[:-5], "human"),  # the closing tag is cut
        (_REMINDER + "\n" + _NOTE, "harness"),  # a reminder first is harness, as today
        ("﻿" + _NOTE, "human"),  # a byte-order mark before the tag
        (_NOTE.upper(), "human"),  # case-sensitive
        # Peer sessions, and the harness's own lines.
        (_PEER, "peer_message"),
        ("<system-reminder>do the thing</system-reminder>", "harness"),
        ("<local-command-stdout>out</local-command-stdout>", "harness"),
        ("<local-command-caveat>note</local-command-caveat>", "harness"),
        ("<command-name>/compact</command-name>", "harness"),
        ("<command-flag>--all</command-flag>", "harness"),
        ("[Cross-session idle notice] a peer is idle", "harness"),
        ("[Cross-session delivery notice] delivered", "harness"),
        ("Here is a note offered by a side agent:\n\nthe note", "side_agent_note"),
        ("Your claude.ai usage limit has reset. Continue.", "auto_continuation"),
        # Ordinary owner prompts, wrapped or not.
        ("fix the executor pipeline bug", "human"),
        ("can you look into the <task-notification> handling?", "human"),
        ('<pasted_content id="1a2b">\nsome text\n</pasted_content id="1a2b">', "human"),
        ("[The owner is typing this through a chat channel] hello", "human"),
        ("<agent-message>from an agent</agent-message>", "human"),
        # The transcript's own wrapper for a peer message never reaches the hook.
        ("Another Claude session sent a message: hi", "human"),
        ("", "human"),
        ("   \n ", "human"),
    ],
)
def test_classify_turn(prompt: str, kind: str) -> None:
    assert classify_turn(prompt) == kind
    assert kind in KINDS


def test_kinds_are_the_closed_set() -> None:
    assert KINDS == (
        "human",
        "side_agent_note",
        "task_notification",
        "peer_message",
        "auto_continuation",
        "harness",
    )


def test_a_long_run_of_unclosed_tags_is_one_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """The walk is linear: an adversarial prompt costs one search, not one per tag."""
    calls = {"n": 0}
    real = turn_kind._find

    def _counting(text: str, sub: str, start: int) -> int:
        calls["n"] += 1
        return real(text, sub, start)

    monkeypatch.setattr(turn_kind, "_find", _counting)
    assert classify_turn("<task-notification>" * 10_000) == "human"
    assert calls["n"] == 1


def test_many_whole_blocks_cost_one_search_each(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}
    real = turn_kind._find

    def _counting(text: str, sub: str, start: int) -> int:
        calls["n"] += 1
        return real(text, sub, start)

    monkeypatch.setattr(turn_kind, "_find", _counting)
    block = "<task-notification></task-notification>"
    assert classify_turn(block * 5_000) == "task_notification"
    assert calls["n"] == 5_000


@pytest.mark.parametrize(
    ("prompt", "name"),
    [
        (_PEER, "build-7"),
        (
            '<cross-session-message from-name="genesis.10_a">x</cross-session-message>',
            "genesis.10_a",
        ),
        ('<cross-session-message from-name="a b">x</cross-session-message>', "another session"),
        ('<cross-session-message from-name="">x</cross-session-message>', "another session"),
        (
            '<cross-session-message from-name="' + "a" * 41 + '">x</cross-session-message>',
            "another session",
        ),
        ('<cross-session-message from-name="' + "a" * 40 + '">x</cross-session-message>', "a" * 40),
        ('<cross-session-message from-name="x<y">x</cross-session-message>', "another session"),
        # A name after the opening tag ends is text, not the sender.
        (
            '<cross-session-message from="uds:x">from-name="spoof" text</cross-session-message>',
            "another session",
        ),
        ('<cross-session-message xfrom-name="spoof">t</cross-session-message>', "another session"),
        ('<cross-session-message from-name="build-7"', "another session"),  # no closing '>'
        ("plain text", "another session"),
    ],
)
def test_peer_name(prompt: str, name: str) -> None:
    assert peer_name(prompt) == name


# ── The four existing prefix tables (transcript rows) ───────────────────────
#
# Each entry either classifies as not the owner's turn, or is listed here with
# the reason the hook keeps treating it as the owner's (recall runs, as today).
_SAMPLES = {
    "<command-name>": "<command-name>/model</command-name>",
    "<command-message>": "<command-message>model</command-message>",
    "<command-": "<command-args>x</command-args>",
    "<local-command": "<local-command-stdout>ok</local-command-stdout>",
    "<system-reminder>": _REMINDER,
    "<task-notification": _NOTE,
}
_DIVERGENT = {
    "Caveat: The messages below were generated by the user": "transcript row beside a local command",
    "Caveat:": "transcript row beside a local command",
    "[Request interrupted": "transcript marker, not a submitted prompt",
    "This session is being continued": "compaction summary; recall on it is unchanged",
    "<bash-": "`!` passthrough; the hook has always treated it as the owner's",
    "<user-prompt-submit-hook": "hook output recorded in the transcript",
}


def _script_tuple(path: Path, name: str) -> tuple[str, ...]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            return tuple(ast.literal_eval(node.value))
    raise AssertionError(f"{name} not found in {path}")


def test_existing_prefix_tables_are_all_accounted_for() -> None:
    from genesis.cc.resume_marker.render import SKIP_USER_PREFIXES
    from genesis.session_awareness.accumulator import _NON_THEMATIC_PREFIXES
    from genesis.session_awareness.transcript import NON_PROMPT_PREFIXES

    precompact = _script_tuple(_REPO / "scripts" / "genesis_precompact.py", "_NON_PROMPT_PREFIXES")
    entries = (
        set(NON_PROMPT_PREFIXES)
        | set(precompact)
        | set(SKIP_USER_PREFIXES)
        | set(_NON_THEMATIC_PREFIXES)
    )
    unaccounted = entries - set(_SAMPLES) - set(_DIVERGENT)
    assert not unaccounted, f"new prefix-table entries to classify: {sorted(unaccounted)}"
    for entry, sample in _SAMPLES.items():
        assert sample.startswith(entry)
        assert classify_turn(sample) != "human", entry


@pytest.mark.parametrize(
    ("prompt", "body"),
    [
        (_PEER, "please look at the failing test"),
        ("  " + _PEER + "\n", "please look at the failing test"),
        ('<cross-session-message from-name="b">a > b</cross-session-message>', "a > b"),
        ('<cross-session-message from-name="b">no closing tag', "no closing tag"),
        ('<cross-session-message from-name="b">', ""),
        ('<cross-session-message from-name="b"', '<cross-session-message from-name="b"'),
        ("plain owner text", "plain owner text"),
    ],
)
def test_peer_body(prompt: str, body: str) -> None:
    assert peer_body(prompt) == body
