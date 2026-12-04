"""The SessionEnd hook that takes the done-marker's ✓ off a resumed session (#5152).

Shapes follow what Claude Code 2.1.299 was measured to write: a resumed
session re-appends its custom title after every turn, and /clear starts a new
transcript that opens with a copy of the ✓ title. Fixtures are synthetic.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
sys.path.insert(0, str(_HOOKS))

import resume_mark_strip as hook  # noqa: E402

SID = "00000000-0000-4000-8000-000000000001"


def title(value):
    return {"type": "custom-title", "customTitle": value, "sessionId": SID}


def prompt(text="carry on with the fix"):
    return {"type": "user", "message": {"role": "user", "content": text}, "promptSource": "typed"}


def reply(text="done"):
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def write(path, entries, compact=False):
    # Claude Code writes compact JSON; the spaced form covers older writers.
    separators = (",", ":") if compact else None
    path.write_text("".join(json.dumps(e, ensure_ascii=False, separators=separators) + "\n" for e in entries))


def last_title(path):
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    return [e for e in entries if e.get("type") == "custom-title"][-1]["customTitle"]


@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        # marked by the sweep, resumed, and the owner worked: claude re-appends ✓ each turn
        (
            [
                prompt(),
                reply(),
                title("✓ Fix the guard"),
                title("✓ Fix the guard"),
                prompt(),
                reply(),
                title("✓ Fix the guard"),
            ],
            "Fix the guard",
        ),
        # resumed and left without typing anything: still finished
        ([prompt(), reply(), title("✓ Fix the guard"), title("✓ Fix the guard")], None),
        # never marked
        ([prompt(), reply(), title("Fix the guard")], None),
        # already stripped
        ([title("✓ Fix the guard"), prompt(), title("Fix the guard")], None),
        # /clear child: the copied ✓ title opens the file, then the owner works
        ([title("✓ Fix the guard"), prompt("a new question"), reply()], "Fix the guard"),
        # stripped, then marked again by a later sweep with nothing typed since
        ([title("✓ Old"), prompt(), title("Old"), prompt(), reply(), title("✓ Old")], None),
        # a slash command, a meta entry and a harness notice are not owner work
        (
            [
                title("✓ T"),
                prompt("/exit"),
                {"type": "user", "isMeta": True, "message": {"content": "x"}},
                {**prompt("<command-name>/compact</command-name>")},
            ],
            None,
        ),
        # a system-sourced notice, a sidechain prompt, a compact summary, a tool result
        (
            [
                title("✓ T"),
                {**prompt("task finished"), "promptSource": "system"},
                {**prompt(), "isSidechain": True},
                {**prompt("summary"), "isCompactSummary": True},
                {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
            ],
            None,
        ),
        # a queued prompt is owner work
        ([title("✓ T"), {**prompt(), "promptSource": "queued"}], "T"),
        # the owner renamed the session after the mark: the ✓ is already gone
        ([title("✓ T"), prompt(), title("My own name")], None),
        # ✓ titles with different text in one run: the latest text is written back
        ([title("✓ First"), prompt(), title("✓ Second")], "Second"),
        # prompts typed before the mark do not count
        ([prompt(), prompt(), title("✓ T"), title("✓ T")], None),
    ],
)
def test_stripped_title(entries, expected, tmp_path):
    assert hook.stripped_title(entries) == expected
    # the hook reads from the end of the file; both readings must agree
    assert hook.stripped_title_backward(list(reversed(entries))) == expected
    # and the byte-level reader the hook runs agrees too, in both JSON forms
    for compact in (True, False):
        path = tmp_path / f"{compact}.jsonl"
        write(path, entries, compact=compact)
        assert hook.strip(path, SID) is (expected is not None), compact
        if expected is not None:
            assert last_title(path) == expected


def test_the_marker_line_is_read_back_by_the_fast_path(tmp_path):
    # The sweep writes its mark through title_line; the strip must see it.
    path = tmp_path / f"{SID}.jsonl"
    write(path, [prompt(), reply()], compact=True)
    with path.open("a") as handle:
        handle.write(hook.title_line("✓ Fix the guard", SID))
    with path.open("a") as handle:
        handle.write(json.dumps(prompt(), separators=(",", ":")) + "\n")
    assert hook.strip(path, SID) is True
    assert last_title(path) == "Fix the guard"


def test_a_prompt_mentioning_tool_result_still_counts(tmp_path):
    # The byte filter drops tool-result lines by the quoted word; inside prompt
    # text JSON escapes the quotes, so a prompt that mentions it is still read.
    path = tmp_path / f"{SID}.jsonl"
    write(path, [title("✓ T"), prompt('why did the "tool_result" fail?')], compact=True)
    assert hook.strip(path, SID) is True
    assert last_title(path) == "T"


def test_strip_appends_one_line_and_never_rewrites(tmp_path):
    path = tmp_path / f"{SID}.jsonl"
    write(path, [title("✓ Fix the guard"), prompt(), reply(), title("✓ Fix the guard")])
    before = path.read_bytes()
    assert hook.strip(path, SID) is True
    after = path.read_bytes()
    assert after.startswith(before) and after.count(b"\n") == before.count(b"\n") + 1
    assert last_title(path) == "Fix the guard"
    assert hook.strip(path, SID) is False  # idempotent: the ✓ is gone


def _run(payload, env=None):
    return subprocess.run(
        [sys.executable, str(_HOOKS / "resume_mark_strip.py")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        timeout=60,
    )


def test_the_hook_is_silent_and_strips(tmp_path):
    path = tmp_path / f"{SID}.jsonl"
    write(path, [title("✓ Fix the guard"), prompt(), reply()])
    run = _run(
        {"session_id": SID, "transcript_path": str(path), "reason": "prompt_input_exit"},
        env={"GENESIS_CC_SESSION": ""},
    )
    assert (run.returncode, run.stdout, run.stderr) == (0, "", "")
    assert last_title(path) == "Fix the guard"


@pytest.mark.parametrize("case", ["dispatched", "missing", "no-path", "garbage"])
def test_the_hook_never_fails_or_creates(tmp_path, case):
    path = tmp_path / f"{SID}.jsonl"
    write(path, [title("✓ T"), prompt()])
    before = path.read_bytes()
    payload = {"session_id": SID, "transcript_path": str(path)}
    env = {"GENESIS_CC_SESSION": ""}
    if case == "dispatched":
        env["GENESIS_CC_SESSION"] = "1"
    elif case == "missing":
        payload["transcript_path"] = str(tmp_path / "absent.jsonl")
    elif case == "no-path":
        payload = {"session_id": SID}
    run = subprocess.run(
        [sys.executable, str(_HOOKS / "resume_mark_strip.py")],
        input="not json" if case == "garbage" else json.dumps(payload),
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        timeout=60,
    )
    assert (run.returncode, run.stdout) == (0, "")
    assert path.read_bytes() == before
    assert not (tmp_path / "absent.jsonl").exists()


def test_a_message_mentioning_the_word_does_not_hide_the_title(tmp_path):
    path = tmp_path / f"{SID}.jsonl"
    write(path, [title("✓ T"), prompt('what does "custom-title" mean?'), reply('a "custom-title" entry is...')])
    assert hook.strip(path, SID) is True
    assert last_title(path) == "T"


@pytest.mark.parametrize("entries", [[], [prompt(), reply()], [title("Plain"), prompt()]])
def test_unmarked_and_empty_files_are_left_alone(tmp_path, entries):
    path = tmp_path / f"{SID}.jsonl"
    write(path, entries)
    before = path.read_bytes()
    assert hook.strip(path, SID) is False
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("after_mark", "stripped"),
    [
        # typed text that is exactly the word, as string content and as a text block
        ({"type": "user", "message": {"role": "user", "content": "tool_result"}}, True),
        ({"type": "user", "message": {"content": [{"type": "text", "text": "tool_result"}]}}, True),
        # typed text quoting the block-type pair is JSON-escaped, so it still counts
        (prompt('my log says "type":"tool_result" twice'), True),
        # a real tool-result block is not owner work
        ({"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}, False),
    ],
)
@pytest.mark.parametrize("compact", [True, False])
def test_the_byte_filter_matches_the_rule_on_tool_result_shapes(tmp_path, after_mark, stripped, compact):
    # Codex round 1 (#5283): the filter dropped any line holding the quoted word.
    path = tmp_path / f"{SID}.jsonl"
    entries = [title("✓ T"), after_mark]
    assert (hook.stripped_title(entries) is not None) is stripped
    write(path, entries, compact=compact)
    assert hook.strip(path, SID) is stripped


def test_a_user_entry_with_unusual_spacing_still_counts(tmp_path):
    path = tmp_path / f"{SID}.jsonl"
    path.write_text(json.dumps(title("✓ T")) + "\n"
                    + '{"type" : "user", "message": {"content": "carry on"}, "promptSource": "typed"}\n')
    assert hook.strip(path, SID) is True
def test_the_exit_hook_looks_only_within_the_tail_window(tmp_path):
    # A resumed session re-writes its title every turn, so a live mark sits near
    # the end; at exit, a title further back than the window is not read, which
    # bounds the read on unmarked files.
    far = tmp_path / "far.jsonl"
    write(far, [title("✓ Old"), prompt(), reply("x" * 8192)], compact=True)
    assert hook.strip(far, SID, window=4096) is False
    near = tmp_path / "near.jsonl"
    write(near, [reply("x" * 8192), title("✓ New"), prompt()], compact=True)
    assert hook.strip(near, SID, window=4096) is True
    assert last_title(near) == "New"


def test_without_a_window_the_whole_file_is_searched(tmp_path):
    # The morning sweep's backstop has no exit budget: it calls strip() without
    # a window, so a mark beyond the hook's window is still taken off.
    far = tmp_path / "far.jsonl"
    write(far, [title("✓ Old"), prompt(), reply("x" * 8192)], compact=True)
    assert hook.strip(far, SID) is True
    assert last_title(far) == "Old"


def test_the_hook_passes_its_window(tmp_path, monkeypatch):
    import io

    seen = []
    monkeypatch.setattr(hook, "strip", lambda path, sid, window=None: seen.append(window))
    monkeypatch.delenv("GENESIS_CC_SESSION", raising=False)
    path = tmp_path / f"{SID}.jsonl"
    write(path, [title("✓ T"), prompt()])
    payload = json.dumps({"session_id": SID, "transcript_path": str(path)})
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    hook.main()
    assert seen == [hook._TITLE_WINDOW]


def test_a_title_line_starting_just_before_the_window_still_counts(tmp_path):
    # The window bounds where the search may FIND the title token; the line it
    # sits on is read whole even when it starts before the floor.
    path = tmp_path / f"{SID}.jsonl"
    write(path, [reply("x" * 8192), title("✓ Edge"), prompt()], compact=True)
    data = path.read_bytes()
    token = data.rfind(b'"custom-title"')
    assert hook.strip(path, SID, window=len(data) - token) is True
