"""Read the body a ``gh ... create`` command will publish, when it can be known.

Shared by the PreToolUse gates that judge a create by its body, so the rules are
one: a ``--body`` literal with no ``$`` or backtick, a ``--body-file`` no earlier
step of the same command can have written (the push guard's own first-push
``git push`` counts as writing nothing when the command is exactly that push and
the create), the quoted heredoc on ``-F -``, or the
excised ``--body "$(cat <<'EOF' ...)"`` idiom.
Anything else is unknown (None), and each caller decides what unknown means.

Stdlib only, and it reads nothing but the body file it is given: the caller parses
the command (``shell_parse``) and passes the segments and option values in.
"""

from __future__ import annotations

import os
import re
import shlex
import stat

#: The `"$(cat <<'EOF'` idiom's value as the parser leaves it once the heredoc is
#: excised. Matched whole, so text concatenated after its `)"` is never dropped.
_IDIOM_VALUE = re.compile(r"\$\(cat <<'[A-Za-z_][A-Za-z0-9_]*'\n\)")
_CWD_CHANGERS = frozenset({"cd", "pushd", "popd"})
#: The most of a body file this module reads. GitHub refuses an issue body over 65,536
#: characters, which is at most 262,144 bytes of UTF-8, so a real body fits, and
#: anything larger passes unread. It bounds the READ (and the memory it takes), NOT
#: the parse time: 64 KB of hostile markdown already outlasts a hook's budget (see
#: ``issue_premise_gate._PARSE_LIMIT_S``), and that limit is what keeps the parse
#: inside it. Deliberately not the plan gate's 8 MB cap.
_MAX_BODY_BYTES = 256 * 1024
#: The CLOSED allow-list of programs an earlier step may run and still leave a body
#: file readable (owner ruling): none of them can write a file. A plain `git push` is
#: the one addition (AM-36, `_plain_push`). Deliberately not `rg`
#: or `ag` (`--pre` runs a program), nor any other read-only tool: unlisted passes.
_INERT = frozenset({"cd", "echo", "grep", "true", "test", "["})
#: The flags a plain ``git push`` may carry and still count as inert (AM-36). Closed:
#: ``--receive-pack`` and ``--exec`` (and their prefixes) name a program git runs.
_PLAIN_PUSH_FLAGS = frozenset({"-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose"})
#: A push word the shell passes unchanged: argv holds words before expansion, so a
#: brace, `$`, substitution or glob could still become `--exec=...` after this check.
_PUSH_WORD = re.compile(r"[A-Za-z0-9._/:@^+-]+")
_TEE = re.compile(r"(?<![\w-])tee(?![\w-])")
#: The only `>` spellings the rule above exempts, each matched as a WHOLE
#: whitespace-delimited token of the raw command: neither can write the body file.
#: Any other token with a `>` (`2>f`, `2>/dev/nullx`, `>/dev/null`, `&>`, `2>>`) counts.
_STDERR_TOKENS = frozenset({"2>&1", "2>/dev/null"})
#: Tokens end at whitespace and at the list separators `;`, `&&` and `||`, so
#: `2>&1;` is the exempt token followed by a separator. Never `|` or `&` alone:
#: `2>|f` writes, and `&` is part of `2>&1`.
_TOKEN_SPLIT = re.compile(r"\s+|;|&&|\|\|")


def _ancestors(segments, k: int) -> set[int]:
    out, depth = set(), segments[k].depth
    for i in range(k - 1, -1, -1):
        if segments[i].depth < depth:
            out.add(i)
            depth = segments[i].depth
    return out


def _children(segments, k: int) -> list:
    out = []
    for seg in segments[k + 1 :]:
        if seg.depth <= segments[k].depth:
            break
        out.append(seg)
    return out


def _unwrapped(seg) -> bool:
    """The segment runs its program directly: only ``NAME=value`` words before it."""
    try:
        words = shlex.split(seg.raw.lstrip("({! \t"), comments=True)
    except ValueError:
        return False
    words = [w for w in words if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w)] or [""]
    return os.path.basename(words[0]) == seg.exe


def cwd_known(segments, k: int, cwd) -> bool:
    """Whether segment ``k`` runs in ``cwd``: an absolute ``cwd``, no earlier step
    that changes directory, and the create and every segment enclosing it run their
    program directly."""
    return (
        isinstance(cwd, str)
        and os.path.isabs(cwd)
        and not any(s.exe in _CWD_CHANGERS for s in segments[:k])
        and all(_unwrapped(segments[i]) for i in (*_ancestors(segments, k), k))
    )


def _read_body(path: str) -> str | None:
    """The file's text, or None: not a regular file, over ``_MAX_BODY_BYTES``, or not
    UTF-8. The read itself is bounded (procfs reports ``st_size`` 0), and the open
    never blocks on a FIFO."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = b""
        while len(data) <= _MAX_BODY_BYTES:
            chunk = os.read(fd, _MAX_BODY_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
        return None if len(data) > _MAX_BODY_BYTES else data.decode("utf-8")
    except (OSError, ValueError):  # ValueError includes UnicodeDecodeError
        return None
    finally:
        os.close(fd)


def _plain_push(seg) -> bool:
    """``git push`` with only ``_PLAIN_PUSH_FLAGS`` and literal words, and no ``ext::``-style
    remote (a transport that runs a command)."""
    return (
        seg.exe == "git"
        and seg.argv[1:2] == ["push"]
        and all(
            _PUSH_WORD.fullmatch(w)
            and "::" not in w
            and (not w.startswith("-") or w in _PLAIN_PUSH_FLAGS)
            for w in seg.argv[2:]
        )
    )


def _inert(seg) -> bool:
    """The segment runs a program on ``_INERT`` directly: its first raw word is that
    program (no ``NAME=value`` before it, no wrapper), and a grep has no ``--pre*``.

    A plain ``git push`` counts too (AM-36): the push guard requires a branch's first
    push and its ``gh pr create`` in one command, and a push whose only flags are in
    ``_PLAIN_PUSH_FLAGS`` writes no body file."""
    if seg.exe not in _INERT and not _plain_push(seg):
        return False
    try:
        words = shlex.split(seg.raw.lstrip("({! \t"), comments=True)
    except ValueError:
        return False
    if not words or os.path.basename(words[0]) != seg.exe:
        return False
    return not (seg.exe == "grep" and any(w.startswith("--pre") for w in seg.argv[1:]))


#: The options a trusted first-step push may carry (#5215, spec D1): none of them
#: names a program or writes a worktree file. Unlisted means untrusted.
_PUSH_FLAGS = frozenset({"-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose", "--no-verify"})
#: Starts with neither `-` (an option) nor `:` (a `:br` refspec deletes a branch).
_REFSPEC = re.compile(r"[A-Za-z0-9._/][A-Za-z0-9._/:-]*")
#: No character of these may appear before the first `&&`: the push guard's own
#: `_SINGLE_PUSH_FORBIDDEN` (a test keeps the two equal), plus `#` (a comment;
#: today the argv comparison in `_trusted_push` refuses it first). It covers the
#: separators and, with them, `\r`: shlex splits words on it and bash does not, so
#: `git push origin<CR>./r` would read as remote `origin` while bash pushes to the
#: local path `origin<CR>./r` and runs that repository's hooks.
_PUSH_TEXT_FORBIDDEN = frozenset(";&|<>(){}$`\\\n\r*?[#")


def _trusted_push(seg, raw: str) -> bool:
    """``seg`` is the push guard's own first-push step: a top-level plain
    ``git push [flags] [origin [refspec]]`` and the whole text before the
    command's first ``&&`` (#5215). Any other remote word is out because git takes
    a word that names no remote as a path (``r`` reaches ``<toplevel>/r.git``),
    and a push to a local repository runs that repository's hooks.

    Residual, stated rather than refused: anything in effect when the push runs
    can still run a program, or write a file, after the body file was read. That
    is a hook (pre-push, reference-transaction, which ``--no-verify`` does not
    skip, or one under ``core.hooksPath``); git config (``remote.origin.url``,
    ``pushurl``, ``receivepack`` or ``vcs`` re-pointed,
    ``url.*.insteadOf``/``pushInsteadOf``, ``core.sshCommand``,
    ``core.askPass``, a ``credential.helper`` other than the default,
    ``push.gpgSign``, ``push.recurseSubmodules``, the ``trace2`` targets, and for
    a bare ``git push`` the branch's ``remote``/``pushRemote`` and
    ``remote.pushDefault``); a legacy ``.git/remotes/origin`` or
    ``.git/branches/origin`` file; a ``git`` earlier on ``PATH``, or a shell alias
    or function named ``git``; and variables the hook cannot see
    (``GIT_SSH_COMMAND``, ``GIT_EXEC_PATH``, ``GIT_CONFIG_*``). The hook, config
    and file members need an earlier command to set them up; the rest are the
    environment the session runs in, which this hook cannot see. A process
    started earlier (a background job, another session) can also rewrite the
    file while the push runs; the push widens that window from milliseconds to a
    network round trip. The push also writes inside the git directory (``-u``
    rewrites its config), so a body file there is read before the push and
    published after it."""
    if seg.depth or seg.exe != "git" or seg.raw.lstrip()[:1] in ("!", "(", "{"):
        return False
    try:
        words = shlex.split(seg.raw, comments=True)
    except ValueError:
        return False
    if words != list(seg.argv) or words[:2] != ["git", "push"]:
        return False
    left = raw.partition("&&")[0]
    if any(c in _PUSH_TEXT_FORBIDDEN for c in left):
        return False
    try:
        if shlex.split(left) != words:
            return False
    except ValueError:
        return False
    positionals = []
    for word in words[2:]:
        if word.startswith("-"):
            if word not in _PUSH_FLAGS:
                return False
        else:
            positionals.append(word)
    if len(positionals) > 2 or (positionals and positionals[0] != "origin"):
        return False
    return len(positionals) < 2 or bool(_REFSPEC.fullmatch(positionals[1]))


def _writes_nothing_before(segments, k: int, raw: str) -> bool:
    """No step before the create at ``k`` can have written the body file: each runs an
    ``_INERT`` program, and the raw command has no ``>`` (quoted or not) outside the
    two exempt whole tokens in ``_STDERR_TOKENS``, and no ``tee``. Or the command is
    exactly the push guard's two steps, a trusted push and the create: a step after
    the create may run while gh reads the file (``create & cp …``, ``create | cp …``),
    so a third step leaves the push untrusted."""
    words = _TOKEN_SPLIT.split(raw)
    if any(">" in w and w not in _STDERR_TOKENS for w in words) or _TEE.search(raw):
        return False
    if k == 1 and len(segments) == 2 and _trusted_push(segments[0], raw):
        return True
    return all(_inert(s) for s in segments[:k])


def _body_file(value, k, seg, segments, raw, cwd_ok, cwd, heredoc):
    """(body, where it was read from), or None when the body cannot be known."""
    if value == "-":
        if heredoc is not None and k == 0 and seg.depth == 0:
            return heredoc, "the heredoc"
        return None
    if not value or "$" in value or "`" in value or any(c in value for c in "*?["):
        return None
    if "<(" in raw or ">(" in raw:
        return None  # a process substitution runs with no segment of its own
    if k and not _writes_nothing_before(segments, k, raw):
        return None  # an earlier step may write it: the file now is stale
    path = os.path.expanduser(value)
    if not os.path.isabs(path):
        if not cwd_ok or not cwd:
            return None
        path = os.path.join(cwd, path)
    body = _read_body(path)
    return None if body is None else (body, path)


def body(opts, k, seg, segments, raw, cwd_ok, cwd, heredoc):
    """(body, where it was read from) for the create at segment ``k``, or None.

    ``opts`` is ``shell_parse.gh_option_values`` over the create's argv, ``raw`` the
    whole command, and ``heredoc`` the body ``shell_parse.excise_data_heredoc`` cut
    from it (or None)."""
    # A substitution inside the create runs before gh reads the body, and may write
    # its file or build its text: unknown, except the `$(cat <<'EOF'` idiom's own cat.
    children = _children(segments, k)
    files = [v for n, v in opts if n in ("-F", "--body-file")]
    if files:
        if children:
            return None
        return _body_file(files[-1], k, seg, segments, raw, cwd_ok, cwd, heredoc)
    bodies = [v for n, v in opts if n in ("-b", "--body")]
    if not bodies:
        return None  # gh needs a terminal to ask for one
    value = bodies[-1] or ""
    if heredoc is not None and k == 0 and seg.depth == 0 and _IDIOM_VALUE.fullmatch(value):
        return heredoc, "the heredoc"
    # The argv is past quote removal, so whether bash expanded a `$` or a backtick
    # cannot be read from it: any one makes the body unknown, as for a -F path.
    if "$" in value or "`" in value or children:
        return None
    return value, "the --body argument"
