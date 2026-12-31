"""The closing skill carries the resolution pass and the parking rule, in the right places.

A PR whose delivery read is not DELIVERS is the closing session's to resolve, one PR at
a time (step 1b), and an owner question never holds the queue (queue step 5). This test
reads the skill's text: each rule below must sit in the section that owns it, the
outcomes and the gap-kind table must keep their order, and the sentences those rules
replaced must stay gone. Mutation cases at the end show each rule failing when its
text is removed, swapped or restored.

What no test here does: check that a session follows the text. The replay before the
PR and the post-merge measurement do that.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL = REPO_ROOT / ".claude" / "skills" / "closing-session" / "SKILL.md"
CORE = REPO_ROOT / ".claude" / "skills" / "genesis-development" / "SKILL.md"

_SPEC = importlib.util.spec_from_file_location(
    "every_step", REPO_ROOT / "tests" / "test_scripts" / "test_skill_rules_at_every_step.py"
)
every_step = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(every_step)

# (kind, section-title prefix, items). REQUIRED: each item sits in the section.
# ORDERED: the items appear in this order in the section. BANNED: no item appears
# anywhere in the file. EXCEPTION: every sentence of the section holding the first
# item also holds the second.
RULES: list[tuple[str, str, tuple[str, ...]]] = [
    (
        "REQUIRED",
        "1b.",
        (
            "takes the one higher in this table",
            "A claim wider than the work is `absent`, not `mislabeled`.",
            "The session never changes a read's verdict, never changes a basis pointer's"
            " keyword, and never narrows what a PR claims.",
            "## Delivery gap",
            "Waiting on a maintainer decision:",
            "Departure decision: accepted",
            "A question about a PR that does not deliver is its own question: one PR per question",
            "No session uses `# delivery-override` on its own decision",
            "it is parked, never left waiting in a prompt",
            "even in a turn the owner's message started",
            "given only the fixed brief, as sub-step 7 says",
            "After the owner answers",
            "A heading with nothing under it but the template's comment is no section",
            "Look for the builder's reason before you act on a gap",
            "A gap with a stated reason is a decision: you never fix it, revert it or send"
            " it back on your own",
            "silence is not a statement",
            "a section that says only `None.` is not yet taken as one",
            # Whole rows and clauses, so a changed status, owner or limit is caught,
            # not only a deleted label.
            "| CHANGED | `different` |",
            "| PARTIAL, and what is built is wrong in some case (a refusal or a report"
            " whose content is wrong counts) | `flawed` |",
            "| UNVERIFIABLE on a behaviour point; or a test or evidence the basis asked"
            " for is missing | `unproven` |",
            "| NOT DONE; or the unbuilt part of a PARTIAL point | `absent` |",
            "| the basis pointer names the wrong record, or the body states something"
            " the diff contradicts | `mislabeled` |",
            "a gap with a stated reason, a `flawed` point on one of our own PRs whose body"
            " has no `## Known gaps` section or only `None.` under it",
            "a fork PR at or past its terminal round, a Devin-built PR at or past its"
            " terminal round",
            "on one of our own PRs that Devin did not build, at or past its terminal"
            " round, a `flawed` point",
            "push nothing. Ask for every gap the contributor can close on the same branch",
            "no file under `src/` or `.claude/` or on a critical-lane path",
            "it is applied only on the owner's yes for that one PR",
            "the merge takes the owner's waiver, on that yes for that one PR",
            "gets the owner's acceptance recorded, the `Departure decision: accepted`"
            " comment below, and a fresh read",
            "After the owner accepts or refuses a point that is not DONE",
            "the points it covers, its date and the decision id",
            "given the fixed brief alone (sub-step 7) redoes it",
        ),
    ),
    (
        "ORDERED",
        "1b.",
        (
            "| CHANGED | `different` |",
            "| `flawed` |",
            "| `unproven` |",
            "| `absent` |",
            "| `mislabeled` |",
            "1. **One question to the owner:**",
            "2. **Back to the author:**",
            "3. **You close it:**",
            "4. **One question to the owner, with your case:**",
        ),
    ),
    ("REQUIRED", "1a.", ("`Departure decision: accepted`", "carries a decision id")),
    (
        "REQUIRED",
        "Working the queue",
        (
            "it is never batched as a verdict",
            "Park every owner question and keep working the queue",
            "A parked question approves nothing",
            "Every parked question gets asked",
            "first run `python3 \"$(git rev-parse --show-toplevel)/scripts/turn_origin.py\"`",
            "it outranks every other rule",
            "parked like any other",
            "at the start of your reply to the next message the owner types, and at no other time",
            "anything else, a failed run included, parks",
            "A parked question approves nothing: do not act on your own recommendation,"
            " and take no step on that PR that the answer decides",
            "No channel message is sent about a parked question.",
            "closes with one line saying how many wait and that any message other than"
            " the loop's stored prompt brings them up",
            "park it instead of attempting it, in every turn",
            "The parking rule decides when and how a closing session asks the owner",
            "parked as step 5 says, except a question about a PR that does not deliver,"
            " which stays one PR per question",
        ),
    ),
    ("REQUIRED", "Standing mode", ("a timed wake never opens a prompt",)),
    (
        "REQUIRED",
        "1. Read the status",
        (
            "git merge-tree --write-tree --merge-base=",
            "Never take an open PR as the parent",
            "git read-tree --reset -u",
        ),
    ),
    (
        "REQUIRED",
        "3. Work the findings",
        ("A finding against a stated choice is not yours to fix",),
    ),
    ("EXCEPTION", "Working the queue", ("one batched question", "does not deliver")),
    ("EXCEPTION", "Standing mode", ("Owner questions are still batched", "does not deliver")),
    (
        "BANNED",
        "",
        (
            "ask the owner (step 4)",
            "UNCLEAR: ask the author or the owner",
            "or record it as a true blocker",
            "except to wait for the owner's answer",
            "With the owner present, ask now",
            "stop and ask, and with no user to ask",
            "If you ARE the session with the user present",
            "If the owner typed the message that started this turn",
            "in a turn that is not the owner's, park it",
            "In a turn the owner did not start, park it",
            "a message identical to it is a wake, never the owner",
            "a fork PR at its terminal round",
            "with an entry or `None.` in it",
            "Closing read requested at",
            "Fallback read: no closing session took it",
        ),
    ),
]

#: The core's one sentence that hands a closing session's premise question to step 5.
CORE_SENTENCE = (
    "A closing session parks the question instead of prompting (closing-session,"
    ' "Working the queue", step 5).'
)


def _sections(text: str) -> list[tuple[str, str]]:
    lines = every_step.body_of(text).split("\n")
    hs = every_step.headings(lines)
    return [
        (title, "\n".join(lines[i + 1 : every_step.section_end(hs, k, len(lines))]))
        for k, (i, _level, title) in enumerate(hs)
    ]


def problems(text: str) -> list[str]:
    """Every rule the text breaks; empty when the skill carries the pass and the rule."""
    norm = every_step.norm
    secs = _sections(text)
    whole = norm(text)
    found: list[str] = []

    def section(prefix: str) -> str | None:
        return next((norm(body) for title, body in secs if title.startswith(prefix)), None)

    for kind, where, items in RULES:
        if kind == "BANNED":
            found += [f"banned present: {x!r}" for x in items if norm(x) in whole]
            continue
        body = section(where)
        if body is None:
            found.append(f"no section {where!r}")
            continue
        if kind == "REQUIRED":
            found += [f"missing in {where!r}: {x!r}" for x in items if norm(x) not in body]
        elif kind == "ORDERED":
            pos = -1
            for x in items:
                pos = body.find(norm(x), pos + 1)
                if pos < 0:
                    found.append(f"order broken in {where!r} at {x!r}")
                    break
        else:  # EXCEPTION
            phrase, need = items
            for sentence in re.split(r"(?<=[.;])\s+", body):
                if phrase in sentence and need not in sentence:
                    found.append(f"{where!r}: {phrase!r} without {need!r}")
    return found


def test_the_skill_carries_the_resolution_pass_and_the_parking_rule():
    assert problems(SKILL.read_text(encoding="utf-8")) == []


def test_the_core_hands_a_closing_sessions_premise_question_to_the_parking_rule():
    text = CORE.read_text(encoding="utf-8")
    premise = next(body for title, body in _sections(text) if title.startswith("A premise behind"))
    assert every_step.norm(CORE_SENTENCE) in every_step.norm(premise)


# ── mutations: each rule fails when its text goes ────────────────────────────


def _loose(needle: str) -> re.Pattern[str]:
    """``needle`` matched across the line wraps and indentation of the skill text."""
    return re.compile(r"\s+".join(re.escape(w) for w in needle.split()))


def _delete_all(text: str, needle: str) -> str:
    out, n = _loose(needle).subn("", text)
    assert n, f"mutation found no copy of {needle!r}"
    return out


_REQUIRED = [x for kind, _w, items in RULES if kind in ("REQUIRED", "ORDERED") for x in items]
_BANNED = [x for kind, _w, items in RULES if kind == "BANNED" for x in items]


@pytest.fixture(scope="module")
def skill() -> str:
    return SKILL.read_text(encoding="utf-8")


@pytest.mark.parametrize("needle", _REQUIRED)
def test_deleting_a_required_sentence_is_caught(skill, needle):
    assert problems(_delete_all(skill, needle))


@pytest.mark.parametrize("needle", _BANNED)
def test_restoring_a_replaced_sentence_is_caught(skill, needle):
    head = "### 1b. The resolution pass"
    assert head in skill
    assert problems(skill.replace(head, f"{head}\n\n{needle}\n", 1))


def test_swapping_the_first_and_last_outcome_is_caught(skill):
    first, last = (
        "1. **One question to the owner:**",
        "4. **One question to the owner, with your case:**",
    )
    swapped = skill.replace(first, "\0").replace(last, first).replace("\0", last)
    assert problems(swapped)


def test_swapping_two_rows_of_the_kind_table_is_caught(skill):
    lines = skill.split("\n")
    a = next(i for i, ln in enumerate(lines) if ln.rstrip().endswith("| `flawed` |"))
    b = next(i for i, ln in enumerate(lines) if ln.rstrip().endswith("| `absent` |"))
    lines[a], lines[b] = lines[b], lines[a]
    assert problems("\n".join(lines))


def test_dropping_the_exception_from_a_batching_sentence_is_caught(skill):
    sentence = (
        "Owner questions are still batched across PRs (step 3 above), except a question"
        " about a PR that does not deliver (step 1b)"
    )
    assert _loose(sentence).search(skill), "the Standing mode sentence moved"
    assert problems(
        _loose(sentence).sub("Owner questions are still batched across PRs (step 3 above)", skill)
    )
