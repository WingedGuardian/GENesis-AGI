"""Turn-kind classification of UserPromptSubmit prompts (genesis.memory.turn_kind)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from genesis.memory import turn_kind
from genesis.memory.turn_kind import KINDS, classify_turn, owner_text, peer_body, peer_name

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
        (_PEER + "\n" + _PEER, "peer_message"),
        (_PEER + "\n" + _REMINDER, "peer_message"),
        (_PEER + "\nand what did we decide about the reranker?", "human"),
        (_PEER[:-10], "human"),  # the closing tag is cut
        ('<cross-session-message from-name="b" no closing bracket', "human"),
        # The tag name must end at whitespace or ">": a longer name is another tag.
        ("<cross-session-message>hi</cross-session-message>", "peer_message"),
        ('<cross-session-message\tfrom-name="b">hi</cross-session-message>', "peer_message"),
        ('<cross-session-message-notes from-name="b">hi</cross-session-message>', "human"),
        ("<cross-session-messages>hi</cross-session-message>", "human"),
        (_PEER + '\n<cross-session-message-x a="1">y</cross-session-message>', "human"),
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


def test_peer_blocks_cost_two_searches_each(monkeypatch: pytest.MonkeyPatch) -> None:
    """An attributed tag costs one search for its '>' and one for its close."""
    calls = {"n": 0}
    real = turn_kind._find

    def _counting(text: str, sub: str, start: int) -> int:
        calls["n"] += 1
        return real(text, sub, start)

    monkeypatch.setattr(turn_kind, "_find", _counting)
    block = '<cross-session-message from-name="b">x</cross-session-message>'
    assert classify_turn(block * 2_000) == "peer_message"
    assert calls["n"] == 4_000
    calls["n"] = 0
    assert classify_turn('<cross-session-message from-name="b"' * 5_000) == "human"
    assert calls["n"] == 1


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
        # Not wholly peer blocks: unchanged, as for any owner prompt.
        ('<cross-session-message from-name="b">no closing tag', '<cross-session-message from-name="b">no closing tag'),
        ('<cross-session-message from-name="b">', '<cross-session-message from-name="b">'),
        ('<cross-session-message from-name="b"></cross-session-message>', ""),
        # Two peer blocks: both bodies, no wrapper attributes between them.
        (
            '<cross-session-message from="uds:/run/a.sock" from-name="a">first</cross-session-message>\n'
            '<cross-session-message from="uds:/run/b.sock" from-name="b">second</cross-session-message>',
            "first\nsecond",
        ),
        (_PEER + "\n" + _REMINDER, "please look at the failing test"),
        ('<cross-session-message from-name="b"', '<cross-session-message from-name="b"'),
        ("plain owner text", "plain owner text"),
    ],
)
def test_peer_body(prompt: str, body: str) -> None:
    assert peer_body(prompt) == body


# ── The class lock: a kind that changes recall is judged on the whole prompt ──

_HOOK = _REPO / "scripts" / "proactive_memory_hook.py"

# One sample per whole-prompt kind: a complete block of that kind, which with
# the owner's text after it must read as the owner's turn.
_WHOLE_SAMPLES = {"task_notification": _NOTE, "peer_message": _PEER}


def _strings(node: ast.AST) -> set[str]:
    """String constants in a comparator: a literal, or a tuple/list/set of them."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return {e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
    return set()


def _kinds_the_hook_branches_on() -> set[str]:
    """Every kind the hook compares `kind` against: `kind == "x"`, `"x" == kind`,
    `kind in ("x", ...)` and `kind != "x"`. (Membership through a named set, such
    as _ENVELOPE_KINDS, is outside this lock on purpose: those kinds only skip
    the trail and the fold, which the plan accepts on the opening.)"""
    tree = ast.parse(_HOOK.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        sides = [node.left, *node.comparators]
        if any(isinstance(side, ast.Name) and side.id == "kind" for side in sides):
            for side in sides:
                found |= _strings(side)
    return found


def test_every_kind_the_hook_acts_on_is_judged_on_the_whole_prompt() -> None:
    """A kind the hook changes recall for must be one classify_turn judges on
    the whole prompt, or owner text beside its block would lose recall."""
    acted_on = _kinds_the_hook_branches_on()
    assert acted_on, "the hook no longer compares `kind`: update this test"
    assert acted_on <= turn_kind.WHOLE_PROMPT_KINDS, acted_on - turn_kind.WHOLE_PROMPT_KINDS


@pytest.mark.parametrize("kind", sorted(turn_kind.WHOLE_PROMPT_KINDS))
def test_a_whole_prompt_kind_with_owner_text_is_the_owners(kind: str) -> None:
    assert set(_WHOLE_SAMPLES) == set(turn_kind.WHOLE_PROMPT_KINDS)
    block = _WHOLE_SAMPLES[kind]
    assert classify_turn(block) == kind
    assert classify_turn(block + "\nwhat did we decide here?") == "human"
    assert classify_turn("first, a question\n" + block) == "human"


# ── owner_text: the part of a prompt the owner wrote ─────────────────────────

_SIDE = "Here is a note offered by a side agent:"
_QUOTE = "> Heads up · the build is red\n>\n> **Two shards fail**\n> - one\n> - two"


@pytest.mark.parametrize(
    ("prompt", "text"),
    [
        # An owner prompt is returned as it is, quote lines and blank lines included.
        ("fix the executor pipeline bug", "fix the executor pipeline bug"),
        ("see this:\n\n> quoted line\n\nwhat now?", "see this:\n\n> quoted line\n\nwhat now?"),
        (_NOTE + "\nand also fix the build please", _NOTE + "\nand also fix the build please"),
        # A forwarded note: only what follows its last quoted line.
        (f"{_SIDE}\n\n{_QUOTE}\n\nwhat should we do about it?", "what should we do about it?"),
        (f"{_SIDE}\n\n{_QUOTE}\n\nfirst thought\n\nsecond thought\n", "first thought\nsecond thought"),
        (f"{_SIDE}\n\n{_QUOTE}\r\n\r\nwith windows line ends\r\n", "with windows line ends"),
        (f"{_SIDE}\n\n> one\nnot quoted, inside the note\n> two\n\nthe typed line", "the typed line"),
        (f"{_SIDE}\n\n> one\n   > indented quote\n\nthe typed line", "the typed line"),
        # A separator other than a newline does not end a quoted line.
        (f"{_SIDE}\n\n> one\u2028still the note\n\nthe typed line", "the typed line"),
        (f"{_SIDE}\n\n> one\x0cstill the note\n\nthe typed line", "the typed line"),
        # Known limit: a typed line that starts with ">" reads as the note's.
        (f"{_SIDE}\n\n{_QUOTE}\n\nI think\n> no, quoting you", ""),
        (f"{_SIDE}\n\n{_QUOTE}\n\n> but why?\nand then what?", "and then what?"),
        # A note with nothing typed under it, and a note with no quoted line.
        (f"{_SIDE}\n\n{_QUOTE}", ""),
        (f"{_SIDE}\n\n{_QUOTE}\n\n   \n", ""),
        (f"{_SIDE}\n\nthe note", ""),
        # Turns that are not the owner's.
        (_NOTE, ""),
        (_PEER, ""),
        (_REMINDER, ""),
        ("Your claude.ai usage limit has reset. Continue.", ""),
        ("[Cross-session idle notice] a peer is idle", ""),
        ("", ""),
    ],
)
def test_owner_text(prompt: str, text: str) -> None:
    assert owner_text(prompt) == text
