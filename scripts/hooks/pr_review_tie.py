"""Which branch a reviewer run is tied to, read from its first record and prompt (#5240).

Pure helpers for ``pr_open_review_gate``: no git, no budget, and it never imports the
gate, which runs as ``__main__`` (a second copy would carry its own budget). The gate
reads the worktree and ref lists and passes them in as :class:`Others`.

``tie`` returns two answers. ``today`` is the gate's tie before #5240: the recorded
branch, the directory, or a prompt naming this branch or worktree. ``clears`` is the
stricter one: the first worktree path a prompt names decides; with no such path, a
prompt naming this branch or worktree ties and one naming only another branch does not;
with neither, the recorded branch or the directory decides. ``clears`` implies
``today``. A run tied ``today`` but not ``clears`` still holds what it found and clears
nothing, so a misjudged untie costs a re-run review, never a lost contradiction.
"""

from __future__ import annotations

import functools
import os
import pwd
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import NamedTuple

_WORD_BREAK = re.compile(r"[\s`'\"(),;<>\[\]{}=|*]+")
_RANGE = re.compile(r"\.{2,3}")
_REV_SUFFIX = re.compile(r"[~^]")
_BACKTICK_SPAN = re.compile(r"`([^`\n]+)`")


class Others(NamedTuple):
    """The create directory's worktrees and branches; an unread list stays empty."""

    main: str | None = None  # the main working tree
    linked: Mapping[str, bool] = MappingProxyType({})  # linked worktree path -> detached
    branches: frozenset[str] = frozenset()  # local heads and listed remotes' branch names
    depths: frozenset[int] = frozenset()  # path depths of ``linked``, for a linear lookup


#: No lists read: every run ties as it did before #5240.
NO_OTHERS = Others()


def others_from(main: str | None, linked: Mapping[str, bool], branches: frozenset[str]) -> Others:
    """``Others`` with its depth index, read once per list rather than once per word."""
    depths = frozenset(path.count("/") + 1 for path in linked)
    return Others(main, MappingProxyType(dict(linked)), branches, depths)


@functools.lru_cache(maxsize=1)
def _this_user() -> tuple[str, str] | None:
    """``(name, passwd home)`` of the user the hook runs as, looked up once: a shell reads
    ``~name`` from the passwd entry, not from ``HOME``."""
    try:
        entry = pwd.getpwuid(os.getuid())
    except (KeyError, OSError):
        return None
    return entry.pw_name, entry.pw_dir


@functools.lru_cache(maxsize=1)
def _home() -> str | None:
    """What a bare ``~`` means (``HOME``, else the passwd home), read once."""
    home = os.path.expanduser("~")
    return None if home.startswith("~") else home


def _expand(word: str) -> str | None:
    """A ``~`` word with the home in place, or None when it names a home this cannot read:
    another user's ``~name/...`` (never looked up: one user-database lookup per word turns
    a long prompt into minutes) or a ``~`` with no home. None reads as some other place."""
    if not word.startswith("~"):
        return word
    name, slash, rest = word[1:].partition("/")
    if not name:
        home = _home()
    else:
        me = _this_user()
        home = me[1] if me is not None and name == me[0] else None
    return None if home is None else home + slash + rest


def parse_worktrees(text: str) -> tuple[str, dict[str, bool]] | None:
    """``(main working tree, {linked path: detached})`` from ``git worktree list
    --porcelain``, or None when an entry lacks its ``worktree`` line."""
    entries = [e.splitlines() for e in text.strip().split("\n\n") if e.strip()]
    if not entries or any(not e[0].startswith("worktree ") for e in entries):
        return None
    paths = [e[0].removeprefix("worktree ") for e in entries]
    linked = {
        path: not any(ln.startswith("branch ") for ln in entry)
        for path, entry in zip(paths[1:], entries[1:], strict=True)
    }
    return paths[0], linked


def _under_remotes(ref: str, remotes: frozenset[str]) -> list[str]:
    """The rest of ``ref`` after each listed remote ``r`` it starts with as ``r/``. A
    remote's name may hold a `/` (`team/upstream`), so every match counts, not the first."""
    return [ref[len(r) + 1 :] for r in remotes if ref.startswith(f"{r}/") and len(ref) > len(r) + 1]


def parse_refs(text: str, remotes: frozenset[str]) -> frozenset[str]:
    """Branch names from ``git for-each-ref`` refnames: ``refs/heads/<b>``, and
    ``refs/remotes/<r>/<b>`` for a listed remote ``r``. Other refs never name a branch."""
    names = set()
    for ref in text.split():
        if ref.startswith("refs/heads/"):
            names.add(ref.removeprefix("refs/heads/"))
        elif ref.startswith("refs/remotes/"):
            rests = _under_remotes(ref.removeprefix("refs/remotes/"), remotes)
            names.update(name for name in rests if name != "HEAD")
    return frozenset(names)


def _prompt_words(prompt: str) -> set[str]:
    """The prompt's words, a diff range split and sentence punctuation dropped."""
    return set(_ordered_words(prompt))


def _ordered_words(prompt: str) -> list[str]:
    """``_prompt_words`` in text order, since the first worktree path decides."""
    words: list[str] = []
    for raw in _WORD_BREAK.split(prompt):
        for part in _RANGE.split(raw):
            word = part.rstrip(".,:;!?@")
            if word:
                words.append(word)
    return words


def _path_words(prompt: str) -> list[str]:
    """The prompt's words in text order, each once, NOT split at a diff range: a path with
    `..` in it is read whole, where the range split would cut it before it is read. A
    backtick span is also read whole, ahead of its own words, so a quoted path with a space
    in it is one candidate; a span that is no path falls through to its words. Such a span
    may hold two paths, which is why a `..` may untie and never tie (`_lexical`)."""
    raws: list[str] = []
    at = 0
    for span in _BACKTICK_SPAN.finditer(prompt):
        raws += _WORD_BREAK.split(prompt[at : span.start()])
        raws.append(span.group(1).strip())
        raws += _WORD_BREAK.split(span.group(1))
        at = span.end()
    raws += _WORD_BREAK.split(prompt[at:])
    words = (raw.rstrip(".,:;!?@") for raw in raws)
    return list(dict.fromkeys(word for word in words if word))


def _branch_spellings(word: str, remotes: frozenset[str]) -> list[str]:
    """The branch names a word spells: bare, ``refs/heads/``, ``refs/remotes/<r>/``,
    ``<r>/`` for a listed remote ``r``, either side of a ``:``, a ``~``/``^`` suffix cut.

    Whole names, because a boundary pattern ties `feat/x` to `archive/feat/x`, and
    `release/1.2` to `release/1.2.1`.
    """
    bare = _REV_SUFFIX.split(word, maxsplit=1)[0]
    left, _, right = bare.partition(":")
    names = []
    for spelling in (bare, left, right):
        ref = spelling.removeprefix("refs/heads/").removeprefix("refs/remotes/")
        names.append(ref)
        names += _under_remotes(ref, remotes)
    return names


def _branch_named(words: set[str], head: str, remotes: frozenset[str]) -> bool:
    """A whole word is the branch, or that branch under a real remote, ref prefix or owner."""
    # Every spelling is a substring of its word, so a word without `head` in it is skipped
    # before any spelling is built: the same answer, at the cost of one substring test.
    return any(head in word and head in _branch_spellings(word, remotes) for word in words)


def _branch_is_distinctive(head: str) -> bool:
    """A branch called `fix` or `dev` is a word in nearly any prompt, not a tie."""
    return "/" in head or "-" in head


def _normal(path: str) -> str:
    """``path`` judged by where it points, not by `.`, `..` or `//`."""
    path = os.path.normpath(path)
    if path.startswith("//"):  # POSIX normpath keeps exactly two leading slashes
        path = "/" + path.lstrip("/")
    return path


def _worktree_named(words: set[str], checkout: str, worktree: str, main: str | None = None) -> bool:
    """A path into this checkout, or its bare name when that name is not a plain word.

    Another directory of the same name is another worktree, and a directory called `review`
    is not named by "please review this" or by `src/review.py`. A path is read with `//` and
    `.` collapsed and every `..` kept (`_lexical`), as `_owner` ties, and a relative one also
    against the main working tree ``main``.
    """
    for word in words:
        if "/" not in word:
            if "-" in worktree and word == worktree:
                return True
            continue
        expanded = _expand(word)
        if expanded is None:
            continue  # another user's home: not this checkout
        path = expanded.rstrip("/")
        if path.startswith("/"):
            if _is_inside(_lexical(path), checkout):
                return True
            continue
        if main is not None and _is_inside(_lexical(f"{main}/{path}"), checkout):
            return True
        parts = _lexical(path).split("/")
        if worktree in parts:
            upto = parts[: parts.index(worktree) + 1]
            if len(upto) == 1 and "-" in worktree:
                return True
            if len(upto) > 1 and checkout.endswith("/" + "/".join(upto)):
                return True
    return False


def names_this_worktree(
    words: set[str], paths: list[str], checkout: str, worktree: str, others: Others
) -> bool:
    """`_worktree_named` over the prompt's words and its whole path words (`_path_words`:
    a `..` path and a backtick span unsplit), relative paths read from the main tree. The
    tie and the gate's ``here`` reading both ask this, so they read a path the same way."""
    return _worktree_named(words.union(paths), checkout, worktree, others.main)


def _lexical(path: str) -> str:
    """``path`` with `//` and `.` segments collapsed and every `..` left in place.

    A `..` may climb out of one path joined to another (`a.py,../../this-work`, a backtick
    span of two paths, `:` or `@`), and no reader can tell that from a real parent step.
    So where a `..` leads (`_normal`) may untie a run or mark another worktree, and a path
    names this checkout only when this spelling of it lies inside."""
    parts = [part for part in path.split("/") if part not in ("", ".")]
    return ("/" if path.startswith("/") else "") + "/".join(parts)


def _is_inside(path: object, checkout: str) -> bool:
    return isinstance(path, str) and (path == checkout or path.startswith(f"{checkout}/"))


def _owner(word: str, checkout: str | None, others: Others) -> str | None:
    """``this``, ``other`` or ``detached`` for a word that is a path into a worktree.

    An absolute word (after ``~``), or a relative one resolved against the main working
    tree, where sessions sit. With a checkout, a path under the main tree's
    ``.claude/worktrees/<name>`` for any other ``<name>`` is another worktree even when no
    longer listed (reaped since the review); with none, the head's own earlier worktree
    would read as another.
    """
    if "/" not in word:
        return None
    expanded = _expand(word)
    if expanded is None:
        return "other"  # another user's home: never this checkout, so it never clears
    path = expanded.rstrip("/")
    if not path.startswith("/"):
        if others.main is None:
            return None
        path = f"{others.main}/{path.removeprefix('./')}"
    spelled = _lexical(path)
    path = _normal(path)
    # Only the prefixes as deep as a known worktree can be one: linear in the word, where
    # walking every ancestor was quadratic and never ended on a leading `//`.
    parts = path.split("/")
    depths = others.depths or frozenset(p.count("/") + 1 for p in others.linked)
    if checkout:
        depths |= {checkout.count("/") + 1}
    for depth in sorted(depths, reverse=True):  # deepest first: the innermost worktree
        if depth > len(parts):
            continue
        at = "/".join(parts[:depth])
        if at == checkout:
            # where a `..` leads may untie, never tie (`_lexical`)
            return "this" if _is_inside(spelled, checkout) else None
        if at in others.linked:
            return "detached" if others.linked[at] else "other"
    if checkout and others.main:
        root = f"{others.main}/.claude/worktrees/"
        name = path[len(root) :].split("/", 1)[0] if path.startswith(root) else ""
        if name and root + name != checkout:  # the full path: a namesake elsewhere is another
            return "other"
    return None


def tie(
    first: dict,
    prompt: str,
    head: str,
    checkout: str | None,
    worktree: str | None,
    remotes: frozenset[str],
    base_branch: str | None,
    others: Others = NO_OTHERS,
) -> tuple[bool, bool]:
    """``(today, clears)`` for a run whose first record is ``first``.

    Total: an error inside the rule reads as tied and not clearing, so the run's holds still
    count and it clears nothing (the caller skips a record that raises, which would drop
    its CONTRADICTS)."""
    try:
        return _tie(first, prompt, head, checkout, worktree, remotes, base_branch, others)
    except (ValueError, TypeError, OSError, LookupError, AttributeError):
        return True, False  # never the budget's `_BudgetSpent`, which must reach the gate


def _tie(first, prompt, head, checkout, worktree, remotes, base_branch, others):
    ordered = _ordered_words(prompt)
    words = set(ordered)
    paths = _path_words(prompt)  # each word once, in order; a `..` path read whole
    recorded = first.get("gitBranch")
    # A directory ties only a session that was on this branch or the default one: a
    # session on another feature branch may have reviewed that work here, before this
    # worktree moved on. Naming the branch or worktree in the prompt still ties it.
    held_then = recorded in (head, base_branch, "HEAD", None, "")
    stands = bool(
        recorded == head or (checkout and held_then and _is_inside(first.get("cwd"), checkout))
    )
    names_branch = _branch_is_distinctive(head) and _branch_named(words, head, remotes)
    names_worktree = bool(
        checkout and worktree and names_this_worktree(words, paths, checkout, worktree, others)
    )
    today = stands or names_branch or names_worktree
    if not today:
        return False, False
    owner = next((o for o in (_owner(w, checkout, others) for w in paths) if o), None)
    if owner == "this":
        return True, True
    if owner == "other":
        return True, False
    bare_name = bool(worktree and "-" in worktree and worktree in words)
    if owner == "detached":
        return True, names_branch or bare_name
    if names_branch or names_worktree:
        return True, True
    if base_branch is not None and _names_another_branch(words, head, base_branch, remotes, others):
        return True, False
    return True, stands


def _names_another_branch(words, head, base_branch, remotes, others: Others) -> bool:
    """A word names a listed branch other than this one or the base, with `/` or `-`."""
    for word in words:
        for name in _branch_spellings(word, remotes):
            if (
                name in others.branches
                and name not in (head, base_branch)
                and _branch_is_distinctive(name)
            ):
                return True
    return False
