"""Recognise a pull-request merge spelled through the GitHub API (#2768).

The push guard gates a merge only when it is spelled ``gh pr merge``. The same
merge sent through ``gh api`` skips every merge-gate check, so the guard refuses
that SPELLING and names the gated command. Owner ruling (2026-10-05): a ``gh api``
call that NAMES a merge passes only when it is a plainly spelled read; anything
this module cannot read in full is refused.

What a merge is, from GitHub's own descriptions (REST OpenAPI v1.1.4 and GraphQL
introspection, read 2026-10-05; the ``repositories/{id}`` alias is undocumented
but MEASURED to route): a non-GET to ``pulls/{n}/merge`` or ``.../merge-async``,
or a GraphQL ``mergePullRequest`` / ``enablePullRequestAutoMerge`` /
``enqueuePullRequest`` mutation.

THE SHAPE IS A CLOSED SET, because an argv reader that tries to model gh's flag
parser keeps missing spellings (short-flag groups such as ``-iXPUT``, where pflag
hands the next argument to the first value-taking letter). So:

1. A call whose argv NAMES a merge (a merge path segment after percent-decoding,
   or a mutation name, anywhere except the value of a non-``query`` field) is
   allowed only when its argv is exactly ``gh api <literal endpoint>`` plus flags
   from a read-only allowlist, with an explicit GET when fields are present.
   Anything else is refused.
2. A GraphQL call that names no merge is refused when its query cannot be read:
   stdin, a missing or non-regular file, a file another part of the same command
   could write first, or a document that is not literal (``$(cat f)``).
3. A PUT to an endpoint holding shell text (or a method that may be PUT: shell
   text, a short-flag group containing ``X``, an ``xargs`` carrier) is refused.
   POSTs to variable endpoints are review replies and stay silent; only PUT merges.

MEASURED on one install (2026-10-05) by replaying its 118,197 recorded session
commands (about five months) through this module with no cwd; the replay script
is local to that install, not part of the repo: 28 refusals. One is a real API
merge, 16 are reviewers' probe spellings, and about 10 are ordinary commands
(query files in multi-step commands, whole queries passed as `$(cat f)`); each
of those costs the session one rewrite.

Not covered, by design: deliberately disguised spellings and other programs that
reach the same endpoints, and branch-to-branch merges (``mergeBranch``, REST
``/merges``), which merge no pull request. A ``$(...)`` that only fills a value
inside a visible read query is allowed. This is a tripwire for ordinary
spellings; the boundary that closes the rest is server-side.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import stat
import tempfile
from typing import NamedTuple
from urllib.parse import unquote

from pr_close_predicate import _parse_api

_MERGE_WORD = re.compile(r"(?i)(?:^|/)merge(?:-async)?(?:$|[/?#])")
_MERGE_PATH = re.compile(
    r"(?i)(?:^|/)(?:repos/[^/\s]+/[^/\s]+|repositories/[^/\s]+)"
    r"/+pulls/+(?P<pr>[^/\s]+)/+(?:\./+)*merge(?:-async)?/*(?:[?#].*)?$"
)
_MERGE_MUTATIONS = re.compile(
    r"\b(?:mergePullRequest|enablePullRequestAutoMerge|enqueuePullRequest)\b"
)
_MUTATION = re.compile(r"\bmutation\b")
#: Shell text the guard cannot evaluate: an expansion, a command substitution, or
#: a brace expansion (`{a,b}`, `{a..b}`; gh's own `{owner}` placeholders have
#: neither a comma nor `..`).
_SHELL_TEXT = re.compile(r"[$`]|\{[^{}]*(?:,|\.\.)[^{}]*\}")
#: Anything in a command that runs code the guard does not see as a segment.
_RUNS_UNSEEN = re.compile(r"[<>]\(|\$\(|`")
_GRAPHQL = re.compile(r"(?i)(?:^|/)graphql/?$")
#: A literal GraphQL document opens with one of these; `$(cat f)` does not.
_DOCUMENT_START = ("{", "query", "mutation", "fragment", "subscription", "#")
_FIELD_FLAGS = ("-f", "-F", "--field", "--raw-field")
#: `gh api` flags that cannot write (from `gh api --help`, gh 2.101).
_READ_BOOL_FLAGS = frozenset(
    {
        "--paginate",
        "--slurp",
        "--silent",
        "-i",
        "--include",
        "--verbose",
        "--allow-escape-sequences",
    }
)
_READ_VALUE_FLAGS = frozenset(
    {"--jq", "-q", "--template", "-t", "--cache", "-H", "--header", "--hostname", "-p", "--preview"}
)
#: The short flags of `gh api` that take a value, so `-XPUT` or `-qEXPR` is one
#: flag with a glued value rather than a group of letters.
_VALUE_SHORTS = frozenset({"-X", "-f", "-F", "-H", "-q", "-t", "-p"})
_READ_METHODS = frozenset({"GET", "HEAD"})
#: A bound on the file read inside a PreToolUse hook; past it the file is
#: unreadable (a refusal with a hint), never cut.
_MAX_QUERY_BYTES = 1 << 20
_QUERY_HINT = (
    "If it is not a merge, put the query inline (-f query='...'), or read it from a "
    "file (-F query=@path) in a command of its own."
)
_SPELL_HINT = (
    "If it is not a merge, spell it plainly: gh api <literal endpoint>, with -X and "
    "any fields as separate words."
)


class ApiMerge(NamedTuple):
    reason: str
    pr: str | None
    unreadable: bool
    hint: str = ""


def _is_group(tok: str) -> bool:
    """A short-flag group such as `-iX`: several letters behind one dash."""
    return (
        tok.startswith("-")
        and not tok.startswith("--")
        and len(tok) > 2
        and (tok[:2] not in _VALUE_SHORTS)
    )


#: Output filters: their values shape what is printed and can never write.
_FILTER_FLAGS = ("--jq", "-q", "--template", "-t")
#: Every spelling of a field flag with its value attached in the same word.
_ATTACHED_FIELD = re.compile(r"^(?:-[fF]=?|--field=|--raw-field=)(?P<value>.+)$", re.DOTALL)


def _field_value(tok: str) -> str | None:
    """The `key=value` carried by a field flag written as one word, or None."""
    match = _ATTACHED_FIELD.match(tok)
    return match["value"] if match else None


def _scanned_tokens(argv: list[str]) -> tuple[list[str], list[str]]:
    """``(words, queries)``. ``words`` is every token except field values and the
    values of output filters; ``queries`` is the text of every ``query=`` field,
    in any spelling. A form this does not recognise lands in ``words``, where a
    mutation name counts on its own, so a miss can only over-refuse."""
    words: list[str] = []
    queries: list[str] = []
    expect_field = False
    skip_filter = False
    for tok in argv[1:]:
        if skip_filter:
            skip_filter = False
            continue
        if expect_field:
            expect_field = False
            if tok.startswith("query="):
                queries.append(tok[len("query=") :])
            continue
        if tok in _FIELD_FLAGS:
            expect_field = True
            continue
        if tok in _FILTER_FLAGS:
            skip_filter = True
            continue
        name, eq, _ = tok.partition("=")
        if eq and name in _FILTER_FLAGS:
            continue
        if tok[:2] in ("-q", "-t") and len(tok) > 2 and not tok.startswith("--"):
            continue
        field = _field_value(tok)
        if field is not None:
            if field.startswith("query="):
                queries.append(field[len("query=") :])
            continue
        if tok.startswith("query="):
            queries.append(tok[len("query=") :])
            continue
        words.append(tok)
    return words, queries


def _graphql_code(text: str) -> str:
    """The document with its strings and comments removed (GraphQL spec, Source
    Text): a name inside either cannot execute. An unterminated string returns
    the text unchanged, so a lexing doubt keeps every word visible."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text.startswith('"""', i):
            end = text.find('"""', i + 3)
            if end < 0:
                return text
            out.append(" ")
            i = end + 3
        elif text[i] == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            if j >= n:
                return text
            out.append(" ")
            i = j + 1
        elif text[i] == "#":
            end = text.find("\n", i)
            i = n if end < 0 else end
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _is_merge_mutation(doc: str) -> bool:
    code = _graphql_code(doc)
    return bool(_MUTATION.search(code) and _MERGE_MUTATIONS.search(code))


def _names_merge(argv: list[str]) -> bool:
    """A merge path word or a merge mutation name in the argv, or a query field
    whose document is a merge mutation (outside its strings and comments)."""
    words, queries = _scanned_tokens(argv)
    for tok in words:
        if _MERGE_WORD.search(unquote(tok)) or _MERGE_MUTATIONS.search(tok):
            return True
    return any(_is_merge_mutation(q) for q in queries)


def _plain_read(argv: list[str]) -> bool:
    """`gh api <literal endpoint>` plus read-only flags, and nothing else."""
    if len(argv) < 3 or argv[1] != "api":
        return False
    positionals = 0
    explicit_read = False
    has_fields = False
    i = 2
    while i < len(argv):
        tok = argv[i]
        name, eq, value = tok.partition("=")
        if tok in _READ_BOOL_FLAGS:
            i += 1
        elif name in _READ_VALUE_FLAGS:
            i += 1 if eq else 2
        elif tok[:2] in ("-q", "-t", "-H", "-p") and len(tok) > 2:
            # A read flag with its value attached (`-q.merged`, `-HAccept:...`).
            i += 1
        elif name in ("-X", "--method"):
            method = value if eq else (argv[i + 1] if i + 1 < len(argv) else "")
            if method.upper() not in _READ_METHODS:
                return False
            explicit_read = True
            i += 1 if eq else 2
        elif tok.upper() in ("-XGET", "-XHEAD"):
            explicit_read = True
            i += 1
        elif name in _FIELD_FLAGS:
            has_fields = True
            i += 1 if eq else 2
        elif tok[:2] in ("-f", "-F") and len(tok) > 2:
            has_fields = True
            i += 1
        elif tok.startswith("-") or _SHELL_TEXT.search(tok):
            return False
        else:
            positionals += 1
            i += 1
    return positionals == 1 and (explicit_read or not has_fields)


def _plain_parse(argv: list[str]) -> bool:
    """No short-flag groups and no shell text outside output filters, so the
    parsed method and endpoint are the real ones."""
    words, _ = _scanned_tokens(argv)
    return not any(_is_group(t) or _SHELL_TEXT.search(t) for t in words)


def _read_text(ref: str, cwd: str | None) -> str | None:
    """A regular file named by `@path` or `--input path`, or None. Opened
    non-blocking and checked regular, so a FIFO or a device cannot hang the hook."""
    if ref in ("", "-"):
        return None
    path = ref if os.path.isabs(ref) else (os.path.join(cwd, ref) if cwd else None)
    if path is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, _MAX_QUERY_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(data) > _MAX_QUERY_BYTES:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _graphql_documents(call, cwd: str | None, trusted: bool) -> list[str] | None:
    """Every query document the call would send, or None if one cannot be read."""
    docs: list[str] = []
    for key, value in call.fields:
        if key != "query":
            continue
        from_file = value.startswith("@")
        text = (_read_text(value[1:], cwd) if trusted else None) if from_file else value
        if text is None:
            return None
        docs.append(text)
    if call.input is not None:
        body = _read_text(call.input, cwd) if trusted else None
        if body is None:
            return None
        try:
            query = json.loads(body).get("query")
        except (ValueError, AttributeError):
            return None
        if not isinstance(query, str):
            return None
        docs.append(query)
    if not docs or any(not d.lstrip().startswith(_DOCUMENT_START) for d in docs):
        return None
    # A mutation is a write: shell text inside one could supply the merge.
    # (In a read query it only fills a value, a documented residual.)
    if any(_MUTATION.search(d) and _RUNS_UNSEEN.search(d) for d in docs):
        return None
    return docs


def is_help_only(argv: list[str]) -> bool:
    """Exactly `gh pr merge --help`, `gh pr merge -h` or `gh help pr merge`.

    A closed form on purpose: with any other word present, gh's flag parser may
    hand `--help` to a value flag (`-sb --help` is a squash merge whose body is
    `--help`), so the merge gate must judge it. `gh help pr merge` is gh's help
    command, which prints and merges nothing; the merge-segment scan finds the
    `pr merge` words inside it all the same.
    """
    if len(argv) != 4 or os.path.basename(argv[0]) != "gh":
        return False
    return argv[1:] == ["help", "pr", "merge"] or (
        argv[1:3] == ["pr", "merge"] and argv[3] in ("--help", "-h")
    )


def _through_xargs(raw: str, argv: list[str]) -> bool:
    """Was this gh segment run by xargs, which appends words the guard never sees?"""
    try:
        words = shlex.split(raw)
    except ValueError:
        return re.search(r"(?<![\w-])xargs(?![\w-])", raw) is not None
    head = words[: max(0, len(words) - len(argv))]
    return any(os.path.basename(w) == "xargs" for w in head)


def files_trusted(command: str, n_segments: int) -> bool:
    """A query file is read only when nothing else in the command can write it
    between this check and the read gh makes."""
    return n_segments == 1 and not _RUNS_UNSEEN.search(command)


def api_merge_reason(
    argv: list[str], cwd: str | None, *, raw: str = "", trusted: bool = True
) -> ApiMerge | None:
    """Why this argv merges a PR through the API (or cannot be read), else None.

    ``cwd`` resolves a relative ``@file`` / ``--input`` path (None: unknown, so a
    relative path is unreadable). ``raw`` is the segment's source text, read only
    to notice an ``xargs`` carrier. ``trusted`` is :func:`files_trusted`.
    """
    if len(argv) < 2 or os.path.basename(argv[0]) != "gh" or "api" not in argv[1:]:
        return None
    call = _parse_api(argv)
    via_xargs = bool(raw) and _through_xargs(raw, argv)

    if _names_merge(argv):
        if not via_xargs and _plain_read(argv):
            return None
        endpoint = unquote(call.endpoint) if call and call.endpoint else ""
        match = _MERGE_PATH.search(endpoint)
        named = match or next(
            (m for t in argv[1:] if (m := _MERGE_PATH.search(unquote(t))) is not None), None
        )
        pr = named["pr"] if named is not None else None
        if match is not None and not via_xargs and _plain_parse(argv):
            implied = "POST" if call.fields or call.input is not None else "GET"
            method = (call.method or implied).upper()
            return ApiMerge(f"a REST {method} to pulls/{pr}/merge", pr, False)
        return ApiMerge("a merge spelled in a form this guard cannot read", pr, True, _SPELL_HINT)

    if call is None:
        return None
    method = (call.method or ("POST" if call.fields or call.input is not None else "GET")).upper()
    may_put = (
        method == "PUT"
        or bool(_SHELL_TEXT.search(method))
        or via_xargs
        or any(_is_group(t) and "X" in t for t in argv[1:])
    )
    endpoint = call.endpoint or ""
    # GraphQL is always a POST, so a variable endpoint with an explicit other
    # method (a PR-body PATCH with --input) is not a GraphQL candidate.
    has_query = any(k == "query" for k, _ in call.fields) or (
        call.input is not None and method == "POST"
    )
    if _GRAPHQL.search(unquote(endpoint)) or (_SHELL_TEXT.search(endpoint) and has_query):
        if via_xargs:
            return ApiMerge("a GraphQL request run through xargs", None, True, _QUERY_HINT)
        docs = _graphql_documents(call, cwd, trusted)
        if docs is None:
            return ApiMerge(
                "a GraphQL request whose query this guard cannot read", None, True, _QUERY_HINT
            )
        if any(_is_merge_mutation(d) for d in docs):
            return ApiMerge("a GraphQL merge mutation", None, False)
        return None
    if not endpoint:
        if may_put:
            return ApiMerge("a gh api call with no visible endpoint", None, True, _SPELL_HINT)
        return None
    if _SHELL_TEXT.search(endpoint) and may_put:
        return ApiMerge("a write to an endpoint holding shell text", None, True, _SPELL_HINT)
    return None


# ── The squash body a gated merge may carry ─────────────────────────────────
#
# The merge gate prints `--body-file <path>` so the squash commit on main records
# which head was reviewed (`Squashed-From:`) and which sessions built it
# (`Genesis-Session:`). Text written into the squash commit at merge time is
# outside the scheduled leaks review, so the merge arm never trusts the file: it
# recomputes the body from the live PR and requires the file to be byte-identical.
# The path rules below exist so the file the hook reads is the file gh reads.

#: GitHub caps a PR body at 65,536 characters; at four UTF-8 bytes each, plus the
#: trailers, a legitimate body stays under this. Anything larger is refused unread.
MERGE_BODY_MAX_BYTES = 512 * 1024
#: Either case: prepare-commit-msg stamps the id's leading hex as it found it.
_SESSION_TRAILER = re.compile(r"^Genesis-Session: ([0-9a-fA-F]{8})$")
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_SHELL_INERT_PATH = re.compile(r"[A-Za-z0-9._/-]+")


def merge_bodies_dir() -> str:
    """The one directory a merge's ``--body-file`` may name (symlinks resolved)."""
    return os.path.realpath(os.path.join(os.path.expanduser("~"), "tmp", "merge-bodies"))


def body_file_path(repo: str | None, pr: str, head: str) -> str:
    """Where ``--check-pr`` writes the body for one PR head."""
    owner_repo = _NAME_UNSAFE.sub("_", (repo or "cwd").replace("/", "__"))
    name = f"{owner_repo}__{_NAME_UNSAFE.sub('_', pr)}-{head[:12]}.md"
    return os.path.join(merge_bodies_dir(), name)


def compose_squash_body(pr_body: str | None, head: str, messages: list[str | None]) -> str:
    """The PR body, a blank line, then the trailer block.

    The trailers are ``Squashed-From: <head>`` and each distinct
    ``Genesis-Session: <8hex>`` line from the LAST paragraph of each message
    (where ``prepare-commit-msg`` puts it, and where git reads trailers), in
    first-seen order. A session id is author-asserted, like any commit text. They
    form their own final paragraph, so git reads them as the commit's trailers
    even when the body's last paragraph is itself ``Key: value`` lines. Only the
    END of the body is stripped: an interior trailing space is a markdown break.
    """
    if not _FULL_SHA.match(head or ""):
        raise ValueError("head must be a full lowercase 40-hex sha")
    body = (pr_body or "").replace("\r\n", "\n").rstrip()
    if reserved_trailer_key(body):
        raise ValueError(
            "the PR body has a line starting with a trailer key only the gate writes "
            "(Squashed-From:, Genesis-Session: or a Gate- receipt key); reword it, or "
            "merge without --body-file"
        )
    sessions: list[str] = []
    for message in messages:
        paragraphs = [p for p in (message or "").replace("\r\n", "\n").split("\n\n") if p.strip()]
        for line in (paragraphs[-1] if paragraphs else "").split("\n"):
            m = _SESSION_TRAILER.match(line.rstrip("\r"))
            if m and m.group(1).lower() not in sessions:
                sessions.append(m.group(1).lower())
    trailers = "\n".join([f"Squashed-From: {head}"] + [f"Genesis-Session: {s}" for s in sessions])
    return (body + "\n\n" if body else "") + trailers + "\n"


#: The merge receipt (#5027): ``Gate-*`` trailer lines the merge arm appends to
#: the squash body at allow time, in the same final paragraph as ``Squashed-From``,
#: so the decision lands in the squash commit on main with no extra API call.
#: Every value is checked against a CLOSED grammar before it is written, so no
#: free text (a path, a hostname, a message) can ride into a public commit.
#: A row is ``ok`` (the gate judged it and it passed), ``n/a`` (out of the gate's
#: scope here), ``unverified`` (it passed without being judged: a fail-open read,
#: or a sigil that skips the gate unread) or ``waived`` (a sigil let through what
#: the gate would have blocked). The verdict follows from the rows: OVERRIDDEN when
#: any is waived or a sigil made a gate skip its read (that row is ``unverified``),
#: else PASSED-UNVERIFIED when any is unverified, else PASSED.
RECEIPT_GRAMMAR: dict[str, re.Pattern] = {
    "Gate-verdict": re.compile(r"PASSED|PASSED-UNVERIFIED|OVERRIDDEN"),
    "Gate-rows": re.compile(
        r"[a-z][a-z-]{0,31}=(ok|n/a|waived|unverified)"
        r"( [a-z][a-z-]{0,31}=(ok|n/a|waived|unverified)){0,31}"
    ),
    "Gate-sigils": re.compile(
        r"none|[a-z][a-z-]{0,31}=[a-z][a-z0-9:+-]{0,63}(,[a-z][a-z-]{0,31}=[a-z][a-z0-9:+-]{0,63}){0,15}"
    ),
    "Gate-stand-in": re.compile(
        r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?(,[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?){0,7}@[0-9a-f]{12}"
    ),
    # Only beside a CLI stand-in (``cli-<reviewer>@<head12>``, #5028): the first 12
    # hex of the sha256 of the evidence file the gate read and validated.
    "Gate-stand-in-evidence": re.compile(r"sha256:[0-9a-f]{12}"),
    "Gate-session": re.compile(r"[0-9a-f]{8}"),
    "Gate-install": re.compile(r"[0-9a-f]{8}"),
    "Gate-incomplete": re.compile(r"[A-Za-z-]{1,32}(,[A-Za-z-]{1,32}){0,7}"),
}
_RECEIPT_ORDER = tuple(RECEIPT_GRAMMAR)
#: Lines only the gate writes into a squash body: a PR body line starting with one
#: of these exact keys could pass for a receipt to a reader that picks an earlier
#: trailer block (``git interpret-trailers --parse`` after a ``---`` line), so it
#: is refused. In ANY case and after leading blanks, because git's trailer readers
#: match keys case-insensitively (MEASURED: ``%(trailers:key=gate-verdict)`` reads
#: ``Gate-verdict``). Only the exact keys: ``gate-surface:`` and the like pass.
_RESERVED_TRAILER = re.compile(
    r"(?mi)^[ \t]*(Squashed-From|Genesis-Session|"
    + "|".join(re.escape(k) for k in RECEIPT_GRAMMAR)
    + r")[ \t]*:"
)


def reserved_trailer_key(pr_body: str | None) -> str | None:
    """The first gate-only trailer key a PR body line starts with, as written
    (never the rest of the line), or None. :func:`compose_squash_body` refuses
    such a body; the merge arm names the key so the author can reword it."""
    m = _RESERVED_TRAILER.search((pr_body or "").replace("\r\n", "\n"))
    return m.group(1) if m else None


def compose_receipt(fields: dict[str, str | None]) -> str:
    """The receipt's lines, in a fixed order. A field whose value fails its
    grammar, or is given as None (unknown), is left out and named in
    ``Gate-incomplete`` rather than written raw. A key absent from ``fields`` (not
    applicable, e.g. ``Gate-stand-in`` with no stand-in) is simply not written."""
    lines: list[str] = []
    bad: list[str] = []
    for key in _RECEIPT_ORDER:
        if key == "Gate-incomplete" or key not in fields:
            continue
        if fields[key] is None:
            bad.append(key)  # unknown: named, so an absence is visible
            continue
        value = str(fields[key])
        if RECEIPT_GRAMMAR[key].fullmatch(value):
            lines.append(f"{key}: {value}")
        else:
            bad.append(key)
    if bad:
        lines.append("Gate-incomplete: " + ",".join(bad))
    return "\n".join(lines)


def with_receipt(body: str, receipt: str) -> str:
    """``body`` (a :func:`compose_squash_body` result) with the receipt lines
    joined to its trailer paragraph."""
    return body.rstrip("\n") + "\n" + receipt + "\n" if receipt else body


def strip_receipt(text: str) -> str:
    """``text`` without a trailing receipt block: the last lines, from the first
    ``Gate-*`` line on, when every one of them parses under the grammar. Local and
    network-free, so the merge arm can clear an earlier attempt's receipt before
    any slow gate runs. Anything else is returned unchanged for the full check
    to judge."""
    lines = text.rstrip("\n").split("\n")
    i = len(lines)
    while i > 0 and lines[i - 1].startswith("Gate-"):
        i -= 1
    tail = lines[i:]
    if not tail or i == 0:
        return text
    for line in tail:
        key, sep, value = line.partition(": ")
        if not sep or key not in RECEIPT_GRAMMAR or not RECEIPT_GRAMMAR[key].fullmatch(value):
            return text
    return "\n".join(lines[:i]) + "\n"


def matches_with_receipt(text: str, expected: str) -> bool:
    """True when ``text`` is ``expected`` alone, or ``expected`` plus exactly one
    receipt block every line of which parses under :data:`RECEIPT_GRAMMAR`: the
    file as an earlier attempt of this same merge left it when another hook
    stopped the command after this gate allowed it."""
    if text == expected:
        return True
    head = expected.rstrip("\n") + "\n"
    if not text.startswith(head) or not text.endswith("\n"):
        return False
    lines = text[len(head) :].rstrip("\n").split("\n")
    seen: set[str] = set()
    for line in lines:
        key, sep, value = line.partition(": ")
        if (
            not sep
            or key not in RECEIPT_GRAMMAR
            or key in seen
            or not RECEIPT_GRAMMAR[key].fullmatch(value)
        ):
            return False
        seen.add(key)
    return True


def body_file_path_problem(path: str) -> str | None:
    """Why ``path`` cannot be a merge's ``--body-file``, else None.

    The hook and gh are different processes, possibly in different directories,
    and the hook sees argv BEFORE the shell expands it: a quoted ``'~/x'`` and a
    bare ``~/x`` reach the hook as the same word, but only one is expanded. So
    the path must be absolute, made only of characters no shell rewrites (an
    ALLOWLIST: a deny-list of ``~``, ``$`` and backtick still let a glob such as
    ``[a].md`` through, which bash expands to a different file after the hook has
    read this one), resolve to itself (no symlink, no ``/proc/self`` or
    ``/dev/fd`` alias), and sit directly in :func:`merge_bodies_dir`. A home
    directory with any other character cannot use the file at all, and the
    merge-with line then falls back to the plain command.
    """
    if not path or not os.path.isabs(path):
        return "it must be an absolute path"
    if not _SHELL_INERT_PATH.fullmatch(path):
        return "it may contain only letters, digits and . _ / - (nothing a shell rewrites)"
    if os.path.realpath(path) != path:
        return "it must resolve to itself (no symlink or per-process alias)"
    if os.path.dirname(path) != merge_bodies_dir():
        return f"it must be a file the gate wrote, in {merge_bodies_dir()}"
    return _dir_problem(os.path.dirname(path))


def _dir_problem(directory: str) -> str | None:
    """Why the body directory cannot be trusted, else None. If ``~/tmp`` is a
    symlink into a shared ``/tmp``, someone else may own ``merge-bodies`` and swap
    a file between the hook's read and gh's; only a directory this user owns,
    writable by nobody else, keeps that window closed. Absent is fine: the
    writer creates it, and a read of a missing file fails on its own."""
    try:
        st = os.lstat(directory)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"its directory cannot be checked ({exc.strerror or type(exc).__name__})"
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
        return "its directory must be owned by this user and writable by nobody else"
    return None


def read_body_file(path: str) -> tuple[str | None, str]:
    """``(text, "")`` for a regular UTF-8 file within the size cap, else ``(None, why)``."""
    problem = body_file_path_problem(path)
    if problem:
        return None, problem
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        return None, f"it could not be opened ({exc.strerror or type(exc).__name__})"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "it is not a regular file"
        if st.st_nlink != 1:
            # A second name for the same inode is a way to write it unseen.
            return None, "it has more than one name (a hard link)"
        if st.st_size > MERGE_BODY_MAX_BYTES:
            return None, f"it is larger than {MERGE_BODY_MAX_BYTES} bytes"
        # To EOF: one os.read may legally return less than asked, and a read that
        # stopped where the expected body ends would compare equal while gh reads
        # the rest. The bytes read must also be the whole file, before and after.
        chunks: list[bytes] = []
        total = 0
        while total <= MERGE_BODY_MAX_BYTES:
            chunk = os.read(fd, MERGE_BODY_MAX_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        after = os.fstat(fd)
    finally:
        os.close(fd)
    if len(data) > MERGE_BODY_MAX_BYTES:
        return None, f"it is larger than {MERGE_BODY_MAX_BYTES} bytes"
    if len(data) != st.st_size or (after.st_size, after.st_mtime_ns) != (
        st.st_size,
        st.st_mtime_ns,
    ):
        return None, "it changed while it was being read"
    try:
        return data.decode("utf-8"), ""
    except UnicodeDecodeError:
        return None, "it is not UTF-8"


def write_body_file(path: str, text: str) -> None:
    """Write atomically (temp file, then rename), owner-only, so a merge never
    reads a half-written body from a concurrent ``--check-pr``."""
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    problem = _dir_problem(directory)
    if problem:
        raise PermissionError(problem)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".body-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


#: Every character with which bash turns ONE word the hook reads into something
#: else: `$` and a backtick (a variable or command substitution: `$F` reaches gh
#: as whatever F holds), and brace and glob characters (`{--body,x}` reaches gh as
#: `--body x`). No flag check on the hook's argv can see what they become. The
#: merge-with line the gate prints contains none of them.
_EXPANDS = frozenset("$`{}*?[]")


def shell_rewrites(words: list[str], *, redirects: bool) -> str | None:
    """The first character in ``words`` that lets the shell hand gh something
    other than what the hook parsed, else None.

    ``words`` are WORDS, never the raw command: the raw text keeps a trailing
    comment, and a sigil's reason (`# review-override: accepted P2s?`) must not
    block a merge. The class is "what gh consumes differs from what the hook
    judged", so this refuses the class: expansion characters always (they
    rewrite argv), and with ``redirects`` every ``<`` or ``>`` (a redirect can
    rewrite or replace the body file between the hook's read and gh's). The word
    ``2>&1`` is the one redirect kept, since it touches no file. A gated merge has
    no use for any of these, so a refusal costs one rewrite.
    """
    for word in words:
        if redirects and word == "2>&1":
            continue
        for ch in word:
            if ch in _EXPANDS or (redirects and ch in "<>"):
                return ch
    return None


def command_words(command: str) -> list[str] | None:
    """The command's words with its trailing comment dropped (``shlex``, comments
    on), or None when it cannot be tokenized. Redirect operators stay as words."""
    try:
        return shlex.split(command, comments=True)
    except ValueError:
        return None
