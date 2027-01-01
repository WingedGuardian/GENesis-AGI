"""Builders say in the PR body what they knowingly built differently, and why.

The `## Known gaps` section of the PR body is where a closing session looks for
the builder's reason behind a gap between a PR and its issue before it changes
anything. Four files tell a builder to write that section: CLAUDE.md (the instruction file every session keeps loaded, where
the other PR-body conventions live), the build skill (for this repo's own
build sessions), AGENTS.md (for a contributor's agent, which reads it and may
never see the template) and the PR template (for anyone opening a PR in the
browser). They must name the same heading, or a builder follows one and the
closing session looks for another.

The template's section must also stay empty apart from its comment: an
untouched template must not read as a builder saying "nothing here is
deliberate". The three files an agent reads (CLAUDE.md, the build skill and
AGENTS.md) must each say, in the passage that states the section, that `None.`
is written only after the change was checked against each point, so it is a
statement and not a default. And the two files this repo's own sessions follow
must say what the section is for in the same words.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HEADING = "## Known gaps"
FILES = {
    "CLAUDE.md": REPO / "CLAUDE.md",
    "build skill": REPO / ".claude" / "skills" / "build-session" / "SKILL.md",
    "AGENTS.md": REPO / "AGENTS.md",
    "PR template": REPO / ".github" / "PULL_REQUEST_TEMPLATE.md",
}
# The line that opens the passage stating the section, in each file an agent reads.
LEADS = {
    "CLAUDE.md": "`## Known gaps`:**",
    "build skill": "**State known gaps in the PR body, with the reason.**",
    "AGENTS.md": "**Say what you knowingly built differently, and why.**",
}
CHECK_FIRST = "only after checking the change against each point"
PURPOSE = (
    "The section is where a closing session looks for the reason behind a gap between"
    " the PR and its issue"
)


def _template_section(text: str) -> str:
    """The template's Known gaps section, from its heading to the next heading."""
    lines = text.split("\n")
    start = lines.index(HEADING)
    rest = lines[start + 1 :]
    end = next((i for i, line in enumerate(rest) if line.startswith("## ")), len(rest))
    return "\n".join(rest[:end])


def _passage(name: str) -> str:
    """The paragraph or list item of `name` that states the section, on one line."""
    lines = FILES[name].read_text(encoding="utf-8").split("\n")
    first = next((i for i, line in enumerate(lines) if LEADS[name] in line), None)
    assert first is not None, f"{name} no longer has the line {LEADS[name]!r}"
    rest = lines[first + 1 :]
    end = next(
        (i for i, line in enumerate(rest) if not line.strip() or line.startswith("- ")),
        len(rest),
    )
    return " ".join(" ".join(lines[first : first + 1 + end]).split())


def test_each_file_names_the_heading():
    for name, path in FILES.items():
        assert HEADING in path.read_text(encoding="utf-8"), (
            f"{name} ({path.relative_to(REPO)}) no longer names `{HEADING}`; the four"
            " files must agree on the heading the closing session reads"
        )


def test_each_file_names_the_none_answer():
    for name, path in FILES.items():
        assert "None." in path.read_text(encoding="utf-8"), (
            f"{name} no longer says to write `None.` when there is no gap; an empty"
            " section and a section saying there is none must be told apart"
        )


def test_the_template_has_the_heading_on_its_own_line():
    text = FILES["PR template"].read_text(encoding="utf-8")
    assert HEADING in text.split("\n"), "the template's heading must be a line by itself"


def test_an_untouched_template_section_says_nothing():
    section = _template_section(FILES["PR template"].read_text(encoding="utf-8"))
    without_comments = re.sub(r"<!--.*?-->", "", section, flags=re.S)
    assert not without_comments.strip(), (
        "the template's Known gaps section carries text outside its comment, so a PR"
        f" that leaves the template untouched would read as an answer: {without_comments!r}"
    )


def test_the_build_skill_says_a_rework_carries_the_section():
    text = " ".join(FILES["build skill"].read_text(encoding="utf-8").split())
    start = text.index("**State known gaps in the PR body, with the reason.**")
    paragraph = text[start : text.index("**Copy the plan's Change block", start)]
    assert "A rework carries the section too" in paragraph


def test_none_is_written_only_after_checking_each_point():
    for name in LEADS:
        assert CHECK_FIRST in _passage(name), (
            f"{name} no longer says, where it states the section, that `None.` is written"
            " only after checking the change against each point; without it `None.` reads"
            " as a default answer"
        )


def test_the_session_files_say_what_the_section_is_for_in_the_same_words():
    for name in ("CLAUDE.md", "build skill"):
        assert PURPOSE in _passage(name), (
            f"{name} no longer says the section is where a closing session looks for the"
            " reason behind a gap; the two files must describe the same use"
        )
