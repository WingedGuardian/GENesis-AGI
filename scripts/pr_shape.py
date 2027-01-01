"""Count a PR's changed code lines and size band from its unified diff.

Takes the text of ``git diff -M <base>...<head>`` and returns a counted size:
added and removed lines excluding tests, changelog fragments, prose, binary
files, blanks, full-line comments, and lines moved verbatim elsewhere in the
same diff (a move counts once, as the addition).

Two classifiers are borrowed repo-locally rather than re-invented:
``review_scope.py`` supplies the file-kind judgements (its lane taxonomy is
the same one the review budget uses), and ``readable_body`` from
``check_cc_pin_receipts.py`` supplies PR-body visibility for ``parse_shape``,
so every body-reader in the repo shares one scanner. Both load through
``sys.modules``-registered importlib specs; a failed load raises
``RuntimeError`` rather than silently degrading into a second contract.

Pure functions otherwise, stdlib only (no third-party packages), no
subprocess. The one exception is the command line, the single way every doc
tells a session or builder to size a branch:

    python3 scripts/pr_shape.py [--base origin/main] [--head HEAD] [--json]
    python3 scripts/pr_shape.py --diff-file <path|-> [--json]

It reads the diff through ``review_scope``'s hardened git runner (no external
diff, no textconv, no attributes file, no replace objects: each of those can
empty or shrink a diff at exit 0), prints ``<counted> <band>``, and exits 2
when git fails, so a broken read never reports as a small change.

``--diff-file`` sizes a diff GitHub produced instead (``gh pr diff <N>``, or the
compare API with the diff media type), for a pull request whose commits are not
in the local repository, as for an outside contributor's PR. GitHub computes that
diff server-side, so no local attribute or driver can shrink it. A file that
cannot be read, is empty, or holds no ``diff --git`` line exits 2 for the same
reason: a failed ``gh pr diff > file`` leaves an empty file, not a small change.
So do text that ends part way through a line, text before the first ``diff --git``,
and a file diff that does not parse: a hunk short of its counted lines, headers
with no hunk, a record with no header line, or any line outside a hunk that git
never writes in that position (the parser accepts only the lines git writes there).
A cut that lands exactly between two hunks or two files, or among a file's
extended header lines before ``---``, still parses as a shorter diff; ``--expect``
with the PR's additions, deletions and changed files from ``gh pr view`` refuses
that too, since such a diff's totals differ. The file is read as bytes, so a lone
CR stays inside its line.

What ``--expect`` cannot see: a cut that drops only lines with no ``+`` or ``-``
(a ``\\ No newline`` marker, a ``rename to`` line, part of a binary patch), and a
saved diff edited to keep the same totals under different paths.
"""

from __future__ import annotations

import argparse
import fnmatch
import importlib.util
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

#: The bands are OWNER POLICY, re-checked against measured cost (2026-10-06).
#: `scripts/pr_shape_study.py --out <dir>` re-derives the measurement: the 400
#: most recently created PRs merged into main, each sized by this counter on its
#: verified squash commit, against its review rounds from `review_budget.py`.
#: Run 2026-10-06: 400 used, none excluded (none failed the squash check). PRs
#: merged with no review round (75 of 400) are included.
#:
#: Rounds by counted lines (buckets are half-open, [lo, hi)):
#:
#: | counted lines | PRs | median rounds | p75 | past round 4 |
#: |---|---|---|---|---|
#: | [0, 50) | 148 | 1 | 2 | 6 |
#: | [50, 200) | 118 | 2 | 3 | 7 |
#: | [200, 400) | 66 | 3 | 4 | 10 |
#: | [400, 600) | 27 | 4 | 4.5 | 7 |
#: | [600, 800) | 17 | 4 | 4 | 3 |
#: | [800, 1000) | 10 | 3.5 | 4 | 2 |
#: | [1000, +) | 14 | 4 | 4.75 | 4 |
#:
#: p75 is linear interpolation (Hyndman-Fan type 7), the definition the median
#: also follows.
#:
#: Spearman rho = 0.43 (counted lines); 0.46 for the plain size, which keeps
#: comments and does not pair moves. The study's rule (the first bucket of at
#: least 5 PRs whose median reaches 3 rounds, then 4) puts the shape and
#: override points at 200 and 400 on counted lines, and at 400 and 800 on the
#: plain size. The owner kept 500 and 1000 as a guideline the building session
#: weighs, and the table records what a PR above them typically costs.
#:
#: Caveats on reading the table:
#: - The medians stop rising at 4, but round 4 is not a ceiling: 39 of the 400
#:   PRs ran past it, up to 15 rounds.
#: - 347 of the 400 PRs were created before ROUND_RULE_CUTOVER_ISO. Their reviews
#:   from before the cutover count clean heads as rounds; a PR reviewed across
#:   the cutover mixes both rules. The 53 created after it are too few to place
#:   either point on counted lines (every bucket from 200 up has under 5 PRs).
SHAPE_AT = 500
OVERRIDE_AT = 1001

#: "" covers extensionless executables — the repo carries 13 tracked
#: extensionless shebang scripts (scripts/watchgod, scripts/hooks/pre-push…).
_COMMENT_EXTS = frozenset(
    ".py .sh .yaml .yml .toml .cfg .ini .service .gitignore .gitattributes".split()  # noqa: SIM905
) | {""}
_SLASH_COMMENT_EXTS = {".js", ".ts", ".json5"}

#: Git's C-style escapes for quoted paths; _unquote decodes through this.
_C_ESCAPES = {c: bytes([b]) for c, b in zip('ntabvfr\\"', b'\n\t\a\b\v\f\r\\"', strict=True)}

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_QUOTED_TOKEN_RE = re.compile(r'^"(?:[^"\\]|\\.)*"')
_SHAPE_RE = re.compile(r"^\s*shape\s*:\s*(.*)$", re.IGNORECASE)


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


_MOD_CACHE: dict[str, object] = {}


def _load_sibling(filename: str, name: str):
    """Import a scripts/ sibling by file path, registered before exec.

    Registered in ``sys.modules`` BEFORE ``exec_module`` — dataclasses in the
    sibling resolve their own module out of sys.modules, so exec-ing an
    unregistered module raises. Cached; a failed load raises ``RuntimeError``
    instead of silently degrading into a second contract.
    """
    if name in _MOD_CACHE:
        return _MOD_CACHE[name]
    try:
        path = Path(__file__).resolve().parent / filename
        spec = importlib.util.spec_from_file_location(name, path)
        if not (spec and spec.loader):
            raise RuntimeError(f"cannot load {filename}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(name, None)
            raise
    except Exception as exc:
        raise RuntimeError(f"cannot load {filename}") from exc
    _MOD_CACHE[name] = mod
    return mod


def _exclusion_reason(path: str) -> str | None:
    """Why a file is excluded from the count, or None.

    Order: changelog, then test (fixture corpus, review_scope's category,
    or this counter's own basename/dir rule generalized past .py), then
    prose via review_scope's lane-light rule — which counts `.txt` files
    as code unless the stem is a prose stem (LICENSE, COPYING…).
    """
    scope = _load_sibling("review_scope.py", "_review_scope_for_pr_shape")
    name = _basename(path)
    if name == "CHANGELOG.md" or "changelog.d" in path.split("/")[:-1]:
        return "changelog"
    if (
        scope._is_lane_fixture_corpus(path)
        or scope._category(path) in ("test", "fixture")
        or "tests" in path.split("/")[:-1]
        or fnmatch.fnmatchcase(name, "test_*.*")
        or fnmatch.fnmatchcase(name, "*_test.*")
    ):
        return "test"
    if scope._is_lane_light(path):
        return "prose"
    return None


def _is_comment(content: str, path: str) -> bool:
    stripped, name = content.strip(), _basename(path)
    # Config templates keep the commented-out semantics of the file they
    # instantiate: genesis.yaml.example comments are yaml comments.
    for suffix in (".example", ".template"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    ext = "." + name.rsplit(".", 1)[1] if "." in name else ""
    return (stripped.startswith("#") and ext in _COMMENT_EXTS) or (
        stripped.startswith("//") and ext in _SLASH_COMMENT_EXTS
    )


def _unquote(s: str) -> str:
    """Decode a Git C-quoted path; unquoted input passes through.

    Handles Git's C-style escapes (``\\\\``, ``\\"``, ``\\t``, ``\\n``,
    ``\\a``, ``\\b``, ``\\v``, ``\\f``, ``\\r``) and ``\\ooo`` octal bytes,
    then UTF-8 decodes strictly — non-UTF-8 bytes return the raw escaped
    spelling so distinct paths stay distinct. Never raises.
    """
    try:
        if len(s) < 2 or not (s.startswith('"') and s.endswith('"')):
            return s
        inner = s[1:-1]
        out = bytearray()
        i = 0
        while i < len(inner):
            c = inner[i]
            if c == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt in "01234567":
                    j = i + 1
                    while j < len(inner) and inner[j] in "01234567" and j - i <= 3:
                        j += 1
                    out.append(int(inner[i + 1 : j], 8) & 0xFF)
                    i = j
                    continue
                out.extend(_C_ESCAPES.get(nxt, b"\\" + nxt.encode("utf-8", "replace")))
                i += 2
                continue
            out.extend(c.encode("utf-8", "replace"))
            i += 1
        try:
            # Strict UTF-8: replacement chars would collapse distinct
            # non-UTF-8 paths onto one key, and surrogateescape keys can
            # raise on print — fall back to the raw escaped spelling.
            return bytes(out).decode("utf-8")
        except UnicodeDecodeError:
            return inner
    except Exception:
        return s


def _diff_git_paths(rest: str) -> tuple[str | None, str | None]:
    """Split ``a/<old> b/<new>`` (either side possibly C-quoted) into paths."""

    if not rest.startswith('"'):
        # Same-path file with spaces arrives unquoted as `a/P b/P`; renames
        # with spaces are quoted by git, so a symmetric pair is one path.
        k, rem = divmod(len(rest) - 5, 2)
        if rem == 0 and rest[2 + k : 5 + k] == " b/" and rest[2 : 2 + k] == rest[5 + k :]:
            return rest[5 + k :], rest[5 + k :]

    def token(s: str) -> tuple[str, str]:
        if s.startswith('"'):
            m = _QUOTED_TOKEN_RE.match(s)
            if m:
                return m.group(0), s[m.end() :]
            return s, ""
        head, _, tail = s.partition(" ")
        return head, tail

    a_tok, rem = token(rest)
    b_tok, _ = token(rem.strip())

    def strip_side(tok: str, prefix: str) -> str | None:
        path = _unquote(tok)
        return path[len(prefix) :] if path.startswith(prefix) else None

    return strip_side(a_tok, "a/"), strip_side(b_tok, "b/")


class _FileState:
    def __init__(self, header: str) -> None:
        self.header = header
        self.source_header: str | None = None
        self.git_paths = _diff_git_paths(header)
        self.fallback = self.git_paths[1] or header
        self.new_path: str | None = None
        self.old_path: str | None = None
        self.rename_to: str | None = None
        self.mode_change: tuple[str, str] | None = None
        self.binary = self.unparseable = self.in_hunk = self.seen_hunk = False
        self.headers = False  # a `---` or `+++` line, which git writes only before hunks
        # Where the record's header region stands: "ext" (extended headers), "minus"
        # (just read `---`), "plus" (read `+++`), "binary" (`Binary files`, which ends
        # the record) or "patch" (a `GIT binary patch` body). See count_diff.
        self.stage = "ext"
        self.header_lines = 0
        self.old_rem = self.new_rem = 0
        self.added: list[str] = []
        self.removed: list[str] = []
        # Non-blank changed lines with comments kept: the study's plain size.
        self.plain_added = self.plain_removed = 0
        # Every `+` and `-` line, blank or not: what GitHub reports as the PR's
        # additions and deletions, checked by `--expect`.
        self.raw_added = self.raw_removed = 0

    @property
    def path(self) -> str:
        # `+++ b/` wins; `--- a/` carries deletions (`+++ /dev/null`); then
        # `rename to`; the `diff --git` b-side is the last resort.
        return self.new_path or self.old_path or self.rename_to or self.fallback


def _headers_without_hunk(f: _FileState) -> bool:
    # git writes `---`/`+++` only for a file with text hunks; binary, rename-only,
    # mode-only and empty files carry neither.
    return f.headers and not f.seen_hunk and not f.binary


def _record_incomplete(f: _FileState) -> bool:
    # A record still inside a hunk, one whose headers reached no hunk, or one with
    # no header line at all (git always writes at least an `index` or mode line).
    return f.in_hunk or _headers_without_hunk(f) or f.header_lines == 0


# The extended header lines git writes between `diff --git` and `---` (git-diff(1),
# "Generating patch text with -p").
_EXTENDED_HEADERS = (
    "old mode ",
    "new mode ",
    "deleted file mode ",
    "new file mode ",
    "copy from ",
    "copy to ",
    "rename from ",
    "rename to ",
    "similarity index ",
    "dissimilarity index ",
    "index ",
)

# Git emits a deletion followed by a creation for a type change. The final
# three mode digits are permissions, so 100644 and 100755 are one type.
_TYPE_CHANGE_MODE_RE = re.compile(r"(deleted|new) file mode (100(?:644|755)|120000|160000)")

#: Reported in ``unparseable`` when text comes before the first ``diff --git``.
PREAMBLE = "text before the first diff --git"


def _is_type_change(old: _FileState, new: _FileState, path: str) -> bool:
    return (
        old.mode_change is not None
        and new.mode_change is not None
        and old.mode_change[0] == "deleted"
        and new.mode_change[0] == "new"
        and old.mode_change[1] != new.mode_change[1]
        and not (old.unparseable or new.unparseable or old.rename_to or new.rename_to)
        and old.path == new.path == path
        and old.new_path is None
        and new.old_path is None
        and old.raw_added == new.raw_removed == 0
    )


def _open_hunk(f: _FileState, line: str) -> None:
    m = _HUNK_RE.match(line)
    if m:
        try:
            old_rem = int(m.group(2) or 1)
            new_rem = int(m.group(4) or 1)
        except ValueError:
            # An excessive digit count exceeds Python's integer conversion
            # limit; diagnose it as unparseable rather than raising (the
            # limit itself stays enabled).
            f.unparseable = True
            f.seen_hunk = True
            f.in_hunk = False
        else:
            f.old_rem = old_rem
            f.new_rem = new_rem
            f.in_hunk = f.old_rem > 0 or f.new_rem > 0
            f.seen_hunk = True
    else:
        f.unparseable = True
        f.seen_hunk = True


def count_diff(diff_text: str) -> dict:
    files: list[_FileState] = []
    current: _FileState | None = None
    preamble = False

    # splitlines() would break on Unicode separators (U+2028, U+2029…) — a
    # line containing one must stay ONE line, so split on "\n" only and strip
    # at most one trailing "\r" per line.
    lines = diff_text.split("\n")
    if lines and lines[-1] == "":
        # The final "\n" ends the last line; the empty token after it is not a
        # line, and read as one it could stand in for a missing context line.
        lines.pop()
    for line in lines:
        if line.endswith("\r"):
            line = line[:-1]
        if line.startswith("diff --git "):
            # A new file while the previous record is incomplete (a hunk with
            # counts left, headers with no hunk, or no header line at all).
            if current is not None and _record_incomplete(current):
                current.unparseable = True
            files.append(_FileState(line[len("diff --git ") :]))
            current = files[-1]
            continue
        if current is None:
            preamble = True
            continue
        if current.in_hunk:
            # Inside a hunk EVERYTHING is content — `+++`/`---`/`diff --git`-looking
            # lines are counted like any other added/removed/context line until the
            # header counts run out.
            if line.startswith("\\"):
                continue  # "\ No newline at end of file"
            first = line[0] if line else " "
            if first == "-":
                current.old_rem -= 1
                current.raw_removed += 1
                # Removed lines are classified against the PRE-rename path:
                # a `-# comment` in old.py stays a comment even when the file
                # is being renamed to new.js.
                old = current.old_path or current.path
                if content := line[1:].strip():
                    current.plain_removed += 1
                    if not _is_comment(content, old):
                        current.removed.append(content)
            elif first == "+":
                current.new_rem -= 1
                current.raw_added += 1
                if content := line[1:].strip():
                    current.plain_added += 1
                    if not _is_comment(content, current.path):
                        current.added.append(content)
            elif first == " " or line == "":
                current.old_rem, current.new_rem = current.old_rem - 1, current.new_rem - 1
            else:
                current.unparseable = True
                current.in_hunk = False
                continue
            if current.old_rem < 0 or current.new_rem < 0:
                current.unparseable = True
                current.in_hunk = False
            elif current.old_rem == 0 and current.new_rem == 0:
                current.in_hunk = False
            continue
        # Outside a hunk the parser accepts only the lines git writes in that
        # position, in git's order; any other line marks the file unparseable. A
        # list of malformations stays open, so this is a list of what git writes.
        if current.seen_hunk:
            # After a completed hunk: the next `@@`, or the "\ No newline at end of
            # file" marker (the next `diff --git` is read above).
            if line.startswith("@@"):
                _open_hunk(current, line)
            elif not line.startswith("\\"):
                current.unparseable = True
            continue
        current.header_lines += 1
        stage = current.stage
        if stage == "patch":
            # A binary patch body: `literal`/`delta` lines and base85 data, each
            # starting with a letter, and blank separators.
            if line and not line[0].isalpha():
                current.unparseable = True
        elif stage == "ext" and line.startswith(_EXTENDED_HEADERS):
            if line.startswith(("rename from ", "copy from ")):
                current.source_header = line
            elif line.startswith("rename to "):
                current.rename_to = _unquote(line[len("rename to ") :])
            elif current.header_lines == 1 and (mode := _TYPE_CHANGE_MODE_RE.fullmatch(line)):
                current.mode_change = (mode[1], mode[2][:3])
        elif stage == "ext" and line.startswith("--- "):
            current.headers, current.stage = True, "minus"
            path = _unquote(line[4:].removesuffix("\t"))
            if path != "/dev/null":
                current.old_path = path[2:] if path.startswith("a/") else path
        elif stage == "minus" and line.startswith("+++ "):
            current.stage = "plus"
            path = _unquote(line[4:].removesuffix("\t"))
            if path != "/dev/null":
                current.new_path = path[2:] if path.startswith("b/") else path
        elif stage == "plus" and line.startswith("@@"):
            _open_hunk(current, line)
        elif stage == "ext" and line.startswith("Binary files "):
            current.binary, current.stage = True, "binary"
        elif stage == "ext" and line.startswith("GIT binary patch"):
            current.binary, current.stage = True, "patch"
        else:
            # Anything else, including a line after `Binary files` (which ends
            # the record) and a change line before the first `@@`.
            current.unparseable = True

    # A file still inside a hunk at EOF was truncated mid-hunk; one whose
    # headers reached no hunk was cut between them.
    if current is not None and _record_incomplete(current):
        current.unparseable = True

    first_record: dict[tuple[str, str | None], int] = {}
    type_changes = 0
    # Decoded names can collide. Keep Git's exact spelling and the source
    # header, which disambiguates unquoted renames containing " b/".
    for index, file in enumerate(files):
        first = first_record.setdefault((file.header, file.source_header), index)
        if first == index:
            continue
        a, b = file.git_paths
        if (
            first == index - 1
            and a is not None
            and a == b
            and _is_type_change(files[first], file, a)
        ):
            type_changes += 1
        else:
            file.unparseable = True

    # Each side of a rename is excluded on its OWN path: a test-bound half
    # contributes nothing while the counted half is keyed under its path.
    sides: list[tuple[str, list[str], list[str]]] = []  # (by path, added, removed)
    excluded: dict[str, str] = {}
    # The plain size: every non-blank changed line on the sides that count, with
    # no comment filter and no move pairing (scripts/pr_shape_study.py).
    plain = 0
    for f in files:
        old = f.old_path or f.path
        new_reason = _exclusion_reason(f.path)
        if f.binary or f.unparseable:
            excluded[f.path] = new_reason or ("binary" if f.binary else "unparseable")
            continue
        old_reason = _exclusion_reason(old)
        if old_reason and new_reason:
            excluded[f.path] = new_reason
        elif old_reason:
            excluded[old] = old_reason
            sides.append((f.path, f.added, []))
            plain += f.plain_added
        elif new_reason:
            excluded[f.path] = new_reason
            sides.append((old, [], f.removed))
            plain += f.plain_removed
        else:
            sides.append((f.path, f.added, f.removed))
            plain += f.plain_added + f.plain_removed

    # Moves pair globally across the diff by multiset: a line removed anywhere
    # and added verbatim elsewhere counts once, as the addition.
    additions_pool = Counter(add for _, added, _ in sides for add in added)
    moved = counted = 0
    by_file: dict[str, int] = {}
    for by_path, added, removed in sides:
        file_count = len(added)
        for rem in removed:
            if additions_pool.get(rem, 0) > 0:
                additions_pool[rem] -= 1
                moved += 1
            else:
                file_count += 1
        counted += file_count
        if file_count:
            # Distinct rename sides can share one result path (a path reused
            # after its contents moved to an excluded destination); retain
            # every contribution so sum(by_file.values()) == counted.
            by_file[by_path] = by_file.get(by_path, 0) + file_count

    band = "ok" if counted < SHAPE_AT else "shape" if counted < OVERRIDE_AT else "override"
    return {
        "counted": counted,
        "by_file": by_file,
        "excluded": excluded,
        # Every file whose diff did not parse, whatever category its path is in:
        # ``excluded`` keys a test, prose or changelog path under that category.
        "unparseable": ([PREAMBLE] if preamble else [])
        + sorted(f.path for f in files if f.unparseable),
        "moved": moved,
        "plain": plain,
        # The diff's own totals, comparable with GitHub's additions, deletions
        # and changed files for the same PR (`--expect`).
        "totals": {
            "additions": sum(f.raw_added for f in files),
            "deletions": sum(f.raw_removed for f in files),
            "files": len(files) - type_changes,
        },
        "band": band,
    }


def parse_shape(body: str | None) -> str | None:
    """Return the text after a ``Shape:`` line, or None.

    Visibility (fences, HTML comments) is the shared ``readable_body`` — a
    fenced ``Shape:`` is documentation, not an assertion. An empty value
    masks nothing: the first non-empty one wins.
    """
    if not body:
        return None
    sibling = _load_sibling("check_cc_pin_receipts.py", "_cc_pin_receipts_for_pr_shape")
    for line in sibling.readable_body(body).split("\n"):
        match = _SHAPE_RE.match(line)
        if match:
            # Invisible Unicode format chars (Cf — zero-width space, joiners,
            # bidi controls) are not content; the sibling owns the stripper.
            value = sibling._strip_formatting_chars(match.group(1)).strip()
            if value:
                return value
    return None


# Keep both Git callers on the same paths even with diff.noprefix or
# diff.mnemonicPrefix set in the local configuration.
DIFF_PREFIXES = ("--src-prefix=a/", "--dst-prefix=b/")


def branch_diff(base: str, head: str = "HEAD", cwd: str | None = None) -> str | None:
    """``git diff -M <base>...<head>`` through review_scope's hardened runner, or None.

    ``--submodule=short`` overrides a ``diff.submodule`` setting, whose ``log`` and
    ``diff`` forms write lines git's patch format has no place for, which the
    parser would mark unparseable."""
    scope = _load_sibling("review_scope.py", "_review_scope_for_pr_shape")
    return scope._git(
        ["diff", "--no-color", "--submodule=short", "-M", *DIFF_PREFIXES, f"{base}...{head}"], cwd
    )


_EXPECT_KEYS = ("additions", "deletions", "changedFiles")


def _expect(value: str) -> tuple[int, int, int]:
    # The JSON `gh pr view <N> --json additions,deletions,changedFiles` prints,
    # read by key: gh prints the keys sorted, so no copied order can be wrong.
    try:
        data = json.loads(value)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not all(
        type(data.get(k)) is int and data[k] >= 0 for k in _EXPECT_KEYS
    ):
        raise argparse.ArgumentTypeError(
            "expected what `gh pr view <N> --json additions,deletions,changedFiles` prints"
        )
    a, d, f = (data[k] for k in _EXPECT_KEYS)
    return a, d, f


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Count a branch's changed code lines and its size band.")
    ap.add_argument("--base", default="origin/main", help="merge-base side (default: origin/main)")
    ap.add_argument("--head", default="HEAD", help="branch tip (default: HEAD)")
    ap.add_argument("--json", action="store_true", help="print the full count as JSON")
    ap.add_argument(
        "--diff-file",
        help="size a saved diff GitHub produced (`-` for stdin) instead of reading git; "
        "--base and --head are then ignored",
    )
    ap.add_argument(
        "--expect",
        type=_expect,
        metavar="TOTALS_JSON",
        help="with --diff-file: what `gh pr view <N> --json additions,deletions,changedFiles` "
        "prints; a saved diff whose totals differ exits 2 (it was cut off between two "
        "files or hunks)",
    )
    args = ap.parse_args(argv)
    if args.expect is not None and args.diff_file is None:
        ap.error("--expect needs --diff-file")
    if args.diff_file is not None:
        try:
            if args.diff_file == "-":
                stdin = getattr(sys.stdin, "buffer", None)
                diff = (
                    stdin.read().decode("utf-8", errors="surrogateescape")
                    if stdin is not None
                    else sys.stdin.read()
                )
            else:
                # Bytes, not read_text: newline translation would turn a lone CR
                # inside a line into a line break, so a forged `diff --git` line
                # could move code under an uncounted path. count_diff splits on
                # "\n" only, as git's output does. surrogateescape keeps distinct
                # invalid bytes distinct, so two different lines never read as a move.
                diff = Path(args.diff_file).read_bytes().decode("utf-8", errors="surrogateescape")
        except OSError as exc:
            print(f"pr_shape: could not read {args.diff_file}: {exc.strerror}", file=sys.stderr)
            return 2
        if not any(line.startswith("diff --git ") for line in diff.split("\n")):
            print(
                f"pr_shape: {args.diff_file} is not a unified diff (no `diff --git` line); "
                "a failed `gh pr diff` leaves an empty file, so check that read",
                file=sys.stderr,
            )
            return 2
        if not diff.endswith("\n"):
            print(
                f"pr_shape: {args.diff_file} ends part way through a line; a cut-off "
                "download reads small, so read the diff again",
                file=sys.stderr,
            )
            return 2
    else:
        diff = branch_diff(args.base, args.head, os.getcwd())
    if diff is None:
        print(
            f"pr_shape: could not read `git diff {args.base}...{args.head}`; "
            "fetch the base and check both refs exist",
            file=sys.stderr,
        )
        return 2
    result = count_diff(diff)
    cut = result["unparseable"]
    if args.diff_file is not None and cut:
        print(
            f"pr_shape: {args.diff_file} does not parse ({cut[0]}"
            f"{f' and {len(cut) - 1} more' if len(cut) > 1 else ''}); a cut-off or altered "
            "download reads small, so read the diff again",
            file=sys.stderr,
        )
        return 2
    if args.expect is not None:
        t = result["totals"]
        got = (t["additions"], t["deletions"], t["files"])
        if got != args.expect:
            print(
                f"pr_shape: {args.diff_file} holds {got[0]} additions, {got[1]} deletions "
                f"and {got[2]} files, but the PR has {args.expect[0]}, {args.expect[1]} and "
                f"{args.expect[2]}; a download cut between two files or hunks reads small, "
                "so read the diff again",
                file=sys.stderr,
            )
            return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"{result['counted']} {result['band']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
