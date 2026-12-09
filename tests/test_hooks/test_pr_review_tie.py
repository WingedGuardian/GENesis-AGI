"""`pr_review_tie`: the pure half of the PR-open gate's tie (#5240), in-process.

The gate's own tests drive these through the hook; these pin the parsers and the rule's
cells directly, with synthetic paths.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from tests.conftest import private_module

ROOT = Path(__file__).resolve().parents[2]
t = private_module("pr_review_tie_under_test", ROOT / "scripts" / "hooks" / "pr_review_tie.py")

MAIN = "/repo"
THIS = "/repo/.claude/worktrees/this-work"
OTHER = "/repo/.claude/worktrees/other-work"
DET = "/repo/.claude/worktrees/tool-1"
LISTING = (
    f"worktree {MAIN}\nHEAD 1\nbranch refs/heads/main\n\n"
    f"worktree {THIS}\nHEAD 2\nbranch refs/heads/feat/x\n\n"
    f"worktree {OTHER}\nHEAD 3\nbranch refs/heads/feat/z\n\n"
    f"worktree {DET}\nHEAD 4\ndetached\n\n"
)
REFS = "\n".join(
    [
        "refs/heads/main",
        "refs/heads/feat/x",
        "refs/heads/feat/z",
        "refs/heads/dev",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/feat/r",
        "refs/remotes/pr/feat-p",
        "refs/audit/feat-a",
        "refs/tags/v-1",
    ]
)
REMOTES = frozenset({"origin"})


def _others():
    main, linked = t.parse_worktrees(LISTING)
    return t.Others(main, linked, t.parse_refs(REFS, REMOTES))


def _tie(prompt, recorded="feat/x", head="feat/x", checkout=THIS, base="main", cwd="/elsewhere"):
    worktree = checkout.rsplit("/", 1)[-1] if checkout else None
    first = {"gitBranch": recorded, "cwd": cwd}
    return t.tie(first, prompt, head, checkout, worktree, REMOTES, base, _others())


def test_the_worktree_list_parses_main_linked_and_detached():
    main, linked = t.parse_worktrees(LISTING)
    assert main == MAIN
    assert linked == {THIS: False, OTHER: False, DET: True}


@pytest.mark.parametrize("text", ["", "junk\n\nworktree /x\n", "worktree /m\n\nHEAD 1\n"])
def test_a_list_with_an_entry_lacking_its_worktree_line_does_not_parse(text):
    assert t.parse_worktrees(text) is None


def test_only_heads_and_listed_remote_branches_are_branches():
    assert t.parse_refs(REFS, REMOTES) == {"main", "feat/x", "feat/z", "dev", "feat/r"}


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        (f"Review {THIS}/a.py then {OTHER}/b.py.", (True, True)),
        (f"Review {OTHER}/a.py then {THIS}/b.py.", (True, False)),
        ("Review .claude/worktrees/other-work/a.py.", (True, False)),
        ("Review ./.claude/worktrees/this-work/a.py and feat/z.", (True, True)),
        (f"Review {DET}/a.py for feat/x.", (True, True)),
        (f"Review {DET}/a.py, then {THIS}/a.py.", (True, False)),
        ("Review feat/z.", (True, False)),
        ("Review origin/feat/r.", (True, False)),
        ("Review refs/heads/feat/z~1.", (True, False)),
        ("Review feat/z against feat/x.", (True, True)),
        ("Review this-work against feat/z.", (True, True)),
        ("Review the diff against origin/main.", (True, True)),
        ("Review pr/feat-p and refs/audit/feat-a and v-1.", (True, True)),
        ("Review dev.", (True, True)),
        (f"Review {MAIN}/src/a.py.", (True, True)),
        ("Review the staged diff.", (True, True)),
        (f"Review {MAIN}/.claude/worktrees/gone-work/a.py.", (True, False)),
    ],
)
def test_each_cell_of_the_rule(prompt, expected):
    assert _tie(prompt) == expected


@pytest.mark.parametrize(
    "spelling",
    [
        f"{THIS}/../other-work/a.py",
        "/repo//.claude/worktrees/other-work/a.py",
        "//repo/.claude/worktrees/other-work/a.py",
    ],
)
def test_a_path_is_judged_by_where_it_points_not_its_spelling(spelling):
    assert t._owner(spelling, THIS, _others()) == "other"


@pytest.mark.timeout(20)
@pytest.mark.parametrize("word", ["//cdn.example/y.js", "src=//x", "//", "/" + "a/" * 200_000])
def test_odd_and_huge_path_words_end_at_once(word):
    """W1, N1: the lookup is linear in the word and cannot loop on `//`."""
    started = time.monotonic()
    assert _tie(f"Review {word} and the diff.") == (True, True)
    assert time.monotonic() - started < 2


@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "prompt",
    [
        "Review " + "a/b " * 500_000,
        " ".join(f"~u{i}/a" for i in range(20_000)),
    ],
    ids=["repeated", "user-homes"],
)
def test_a_large_prompt_stays_well_inside_the_budget(prompt):
    """A word is looked up once however often it repeats, and `~user` is not resolved."""
    started = time.monotonic()
    _tie(prompt)
    assert time.monotonic() - started < 3


def test_another_users_home_path_is_some_other_place_and_never_clears():
    """Not resolved (a lookup per word), so it cannot be this checkout; a NUL in the name,
    which made expanduser raise, is read the same way."""
    for word in ("~someone/repo/.claude/worktrees/other-work/a.py", "~a\x00b/x"):
        assert _tie(f"Review {word} please.") == (True, False), word


def test_this_users_home_is_the_passwd_home_as_the_shell_reads_it(monkeypatch):
    """`~me` is the passwd home even when HOME differs; `~` and `~/` follow HOME."""
    t._this_user.cache_clear()
    monkeypatch.setenv("HOME", "/srv/elsewhere")
    try:
        name, home = t._this_user()
        assert home != "/srv/elsewhere"
        assert t._expand(f"~{name}/x") == f"{home}/x"
        assert t._expand("~/x") == "/srv/elsewhere/x"
    finally:
        t._this_user.cache_clear()


@pytest.mark.parametrize(
    "prompt",
    [
        f"Review {MAIN}/../repo/.claude/worktrees/other-work/a.py.",
        f"Review {THIS}/../other-work/a.py.",
    ],
)
def test_a_path_with_dot_dot_is_read_whole_in_a_prompt(prompt):
    """The range split (`main..feat`) must not cut a path before it is read."""
    assert _tie(prompt) == (True, False)


def test_this_users_home_path_is_resolved(monkeypatch):
    monkeypatch.setattr(t, "_this_user", lambda: ("me", "/repo"))
    assert t._owner("~me/.claude/worktrees/other-work/a.py", THIS, _others()) == "other"
    assert t._owner("~me/.claude/worktrees/this-work/a.py", THIS, _others()) == "this"
    assert t._owner("~/.claude/worktrees/this-work/a.py", THIS, _others()) != "other"


def test_a_tie_that_raises_holds_and_never_clears(monkeypatch):
    """W2: an error inside the rule must not drop the run's holds."""

    def boom(*_args):
        raise ValueError("boom")

    monkeypatch.setattr(t, "_owner", boom)
    assert _tie("Review the diff.") == (True, False)


def test_clears_never_holds_without_today():
    assert _tie("Review the staged diff.", recorded="feat/third") == (False, False)
    assert _tie(f"Review {THIS}/a.py.", recorded="feat/third") == (True, True)


def test_with_no_checkout_paths_into_worktrees_untie_and_reaped_paths_do_not():
    assert _tie(f"Review {THIS}/a.py.", head="feat/q", recorded="feat/q", checkout=None) == (
        True,
        False,
    )
    gone = f"Review {MAIN}/.claude/worktrees/gone-work/a.py."
    assert _tie(gone, head="feat/q", recorded="feat/q", checkout=None) == (True, True)


def test_an_unknown_base_turns_only_the_branch_half_off():
    assert _tie("Review feat/z.", base=None) == (True, True)
    assert _tie(f"Review {OTHER}.", base=None) == (True, False)


def test_a_failed_read_ties_as_today():
    first = {"gitBranch": "feat/x", "cwd": "/elsewhere"}
    for prompt in (f"Review {OTHER}.", "Review feat/z."):
        assert t.tie(first, prompt, "feat/x", THIS, "this-work", REMOTES, "main") == (True, True)


def test_the_directory_tie_still_yields_to_another_worktree():
    assert _tie("Review the diff.", recorded="main", cwd=f"{THIS}/src") == (True, True)
    assert _tie(f"Review {OTHER}.", recorded="main", cwd=f"{THIS}/src") == (True, False)


def test_the_moved_helpers_keep_their_contract():
    words = t._prompt_words("Review origin/main..origin/feat/x, and `gate-work`.")
    assert {"origin/main", "origin/feat/x", "gate-work"} <= words
    assert t._branch_named({"origin/feat/x"}, "feat/x", REMOTES)
    assert not t._branch_named({"archive/feat/x"}, "feat/x", REMOTES)
    assert t._worktree_named({"worktrees/this-work/a.py"}, THIS, "this-work")
    assert t._is_inside(f"{THIS}/a", THIS) and not t._is_inside(f"{THIS}-2", THIS)


@pytest.mark.parametrize(
    "spelling",
    [
        "/repo//.claude/worktrees/this-work/a.py",
        "/repo/.claude/worktrees/./this-work/a.py",
        "./.claude/worktrees/./this-work/a.py",
    ],
)
def test_this_checkout_spelled_any_way_ties_a_third_branch_run(spelling):
    """CodeRabbit 4814018579/4814018603 (AM-3): today's tie reads a path naming this
    worktree with `//` and `.` collapsed, as `_owner` does, so a run recorded on a third
    branch counts."""
    assert _tie(f"Review {spelling} please.", recorded="feat/third") == (True, True)


def test_a_dot_dot_into_this_checkout_unties():
    """AM-5: a `..` can climb out of one path joined to another, so where it leads never
    ties; a review naming this worktree that way re-runs."""
    assert _tie(f"Review {OTHER}/../this-work/a.py please.", recorded="feat/third") == (
        False,
        False,
    )


def test_a_dot_dot_path_out_of_this_checkout_still_does_not_clear():
    assert _tie(f"Review {THIS}/../other-work/a.py please.")[1] is False


TEAM = frozenset({"origin", "team/upstream"})


def test_a_remote_whose_name_has_a_slash_lists_its_branches():
    """CodeRabbit 4814018589: `team/upstream` is one remote, not `team`."""
    refs = "refs/remotes/team/upstream/release/fix\nrefs/remotes/team/other\n"
    assert t.parse_refs(refs, TEAM) == {"release/fix"}
    assert t.parse_refs("refs/remotes/origin/release/fix", TEAM) == {"release/fix"}


def test_a_branch_under_a_slashed_remote_is_another_branch():
    first = {"gitBranch": "feat/x", "cwd": "/elsewhere"}
    main, linked = t.parse_worktrees(LISTING)
    for refs in ("refs/remotes/team/upstream/release/fix", "refs/remotes/origin/release/fix"):
        others = t.Others(main, linked, t.parse_refs(refs, TEAM))
        for prompt in ("Review team/upstream/release/fix.", "Review origin/release/fix."):
            got = t.tie(first, prompt, "feat/x", THIS, "this-work", TEAM, "main", others)
            assert got == (True, False), (refs, prompt)


def _spaced(prompt, checkout=THIS, recorded="feat/x"):
    main, linked = t.parse_worktrees(LISTING)
    linked = {**linked, "/srv/wt/other work": False, checkout: False}
    others = t.Others(main, linked, t.parse_refs(REFS, REMOTES))
    first = {"gitBranch": recorded, "cwd": "/elsewhere"}
    worktree = checkout.rsplit("/", 1)[-1]
    return t.tie(first, prompt, "feat/x", checkout, worktree, REMOTES, "main", others)


def test_a_backticked_path_with_a_space_is_read_whole():
    """CodeRabbit 4814018592: a backtick span is one candidate path, in prompt order."""
    assert _spaced(f"Review `/srv/wt/other work/a.py`, then `{THIS}/b.py`.") == (True, False)
    assert _spaced(f"Review `{THIS}/b.py`, then `/srv/wt/other work/a.py`.") == (True, True)


_JOINED_SPANS = [
    f"{OTHER}/a.py /../../this-work/b.py",
    f"{OTHER}/a.py ../../../this-work/b.py",  # CodeRabbit 4817746646
    f"{OTHER}/a.py\t../../../this-work/b.py",
    f"{OTHER}/a.py, ../../../this-work/b.py",
    f'{OTHER}/a.py "../../../this-work/b.py"',
    f"{OTHER}/a.py x/../../../../this-work/b.py",
    f"{OTHER}/a.py ./../../../this-work/b.py",
    ".claude/worktrees/other-work/a.py ../../../this-work/b.py",
    f"{OTHER}/a.py,../../../this-work/b.py",  # fix review: joins with no whitespace
    f"{OTHER}/a.py;../../../this-work/b.py",
    f"{OTHER}/a.py|../../../this-work/b.py",
    f'{OTHER}/a.py"../../../this-work/b.py',
]


@pytest.mark.parametrize("span", _JOINED_SPANS)
def test_a_backtick_span_of_two_paths_never_ties_this_checkout(span):
    """Read whole, a span's `..` can climb from another worktree's path into this checkout.
    Where it points is a guess, so it may untie and never tie: the review, recorded on a
    third branch, stays untied."""
    assert _tie(f"Review `{span}` please.", recorded="feat/third") == (False, False)


@pytest.mark.parametrize("span", _JOINED_SPANS)
def test_a_backtick_span_never_ties_beyond_the_same_words_unquoted(span):
    """The class, not one spelling: reading a span whole adds no tie and no clear over
    reading its words one by one."""
    for recorded in ("feat/third", "feat/x"):
        quoted = _tie(f"Review `{span}` please.", recorded=recorded)
        plain = _tie(f"Review {span} please.", recorded=recorded)
        assert quoted[0] <= plain[0] and quoted[1] <= plain[1], (recorded, quoted, plain)


@pytest.mark.parametrize("join", [":", "@"])
def test_a_single_word_joined_by_a_non_break_character_never_ties(join):
    """`:` and `@` do not break a word, so `a.py:../../../this-work` is one path word; its
    `..` climbs out of the other worktree's path and must not tie (fix review, AM-5)."""
    prompt = f"Review {OTHER}/a.py{join}../../../this-work/b.py please."
    assert _tie(prompt, recorded="feat/third") == (False, False)


def test_this_checkout_with_a_space_in_backticks_ties():
    spaced = "/repo/.claude/worktrees/this work"
    prompt = f"Review `{spaced}/a.py` please."
    assert _spaced(prompt, checkout=spaced, recorded="feat/third") == (True, True)


def test_a_reaped_worktree_named_like_a_checkout_outside_the_root_is_another():
    """CodeRabbit 4814018595 (AM-4): the full path decides, not the directory name."""
    prompt = "Review /repo/.claude/worktrees/gate-work/a.py please."
    assert _tie(prompt, checkout="/tmp/worktrees/gate-work") == (True, False)
