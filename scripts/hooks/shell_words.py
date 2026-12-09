"""Shell word boundaries with offsets into the original text.

One quote, escape and substitution state machine, shared by the guard parser
(``shell_parse.py``, which loads this file and re-exports its scanner) and the
secret scrubber. Stdlib only, no ``genesis`` imports and nothing newer than
Python 3.10 syntax: the scrubber runs under whatever ``python3`` a pane has,
and must stay well inside a hook's time budget, which importing all of
``shell_parse`` does not (about 54 ms warm against the scrubber's 30 ms).

The scanner below (``_TARGET_STOP``, ``_command_sub_end``,
``_redirect_target_end``, ``_word_left_open``) moved here from ``shell_parse``
unchanged. The keyword-only options added to it default off, so every guard
reads exactly what it read before; only the reader functions at the bottom
turn them on.
"""

from __future__ import annotations

_TARGET_STOP = (" ", "\t", "\n", ";", "|", "&", "<", ">", "(", ")")


def _command_sub_end(command: str, i: int, n: int, *, state: list | None = None) -> int:
    """Index just past the matching ``)`` of a ``$(…)`` command substitution that
    opens at ``command[i:i+2] == "$("``.

    QUOTE-, ESCAPE-, and NESTING-aware: a ``)`` inside a single/double-quoted span,
    or backslash-escaped, is DATA — it does NOT close the substitution; a nested
    ``$(…)``/``(…)`` bumps the paren depth; a ``` `…` ``` backtick span is skipped
    whole. This bounds the sub at its TRUE close so a following control operator
    (``&& rm``) can never be swallowed into a redirect target (the Codex-P1
    regression a paren-only balancer caused). Fail-open: an UNTERMINATED sub returns
    ``n`` (consume to EOL) — it never raises (the module's no-crash contract).

    Shared by ``_redirect_target_end`` (target boundary) and ``_substitutions``
    (body extraction) so the two agree on where a ``$()`` ends — one scanner, not
    two divergent paren-counters.

    ``state``, when given, receives ``False`` if the sub never closed (the word
    reader's ``closed`` flag); the return value is the same either way.
    """
    depth, j = 1, i + 2
    q: str | None = None  # in-body quote state
    while j < n:
        ch = command[j]
        if q is not None:
            if q == '"' and ch == "\\" and j + 1 < n:  # \ escapes only inside "…"
                j += 2
                continue
            if ch == q:
                q = None
            j += 1
            continue
        if ch == "\\" and j + 1 < n:  # unquoted backslash escapes the next char
            j += 2
            continue
        if ch in ("'", '"'):  # a quoted span begins — its inner ) is data
            q = ch
            j += 1
            continue
        if ch == "`":  # nested backtick span — skip to its close (or EOL)
            close = command.find("`", j + 1)
            j = close + 1 if close != -1 else n
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    if state is not None:
        state.append(False)
    return n  # unterminated — fail-open to EOL, never raise


def _redirect_target_end(
    command: str,
    j0: int,
    n: int,
    *,
    ansi_c: bool = False,
    nested: bool = False,
    state: list | None = None,
) -> int:
    """Index just past ONE complete redirect-target word starting at ``command[j0]``.

    Bash word grammar for a redirect target: a run ended only by an UNQUOTED,
    UNESCAPED metacharacter (whitespace or one of ``; | & < > ( )``). A backslash
    escapes the next char; single/double quotes open a span that suppresses
    metacharacters (``\\`` active only inside double quotes); a ``$(…)`` command
    substitution (bounded QUOTE/ESCAPE/NESTING-aware via ``_command_sub_end`` — a
    ``)`` inside a quoted operand does NOT close it) and a ``` `…` ``` backtick
    substitution are PART of the word (their inner ``(``/``)`` and spaces do NOT end
    it). This is BOUNDARY detection only — expansion SEMANTICS stay with the
    canonical ``_substitutions`` parser. It generalises the earlier quote-aware
    scanner (which stopped at a bare ``(``) so an UNQUOTED ``2>$(rm x)`` is measured
    as one word and excised from argv whole, not just its leading ``$``.

    ``ansi_c`` reads ``$'…'`` as bash does, with ``\\`` escaping inside it (so
    ``$'it\\'s'`` is one word). ``state``, when given, receives one bool: whether
    every quote and substitution the word opened was closed. Both default off, and
    the guards never pass them.
    """
    j = j0
    wq: str | None = None  # in-word quote state
    closed = True
    while j < n:
        ch = command[j]
        if wq is not None:
            if wq in ('"', "$'") and ch == "\\" and j + 1 < n:
                j += 2
                continue
            if nested and wq == '"' and ch == "$" and j + 1 < n and command[j + 1] == "(":
                sub: list = []
                j = _command_sub_end(command, j, n, state=sub)
                closed = closed and not sub
                continue
            if nested and wq == '"' and ch == "`":
                close = command.find("`", j + 1)
                closed = closed and close != -1
                j = close + 1 if close != -1 else n
                continue
            if ch == wq[-1]:
                wq = None
            j += 1
            continue
        if ch == "\\" and j + 1 < n:  # unquoted backslash escapes the next char
            j += 2
            continue
        if ansi_c and ch == "$" and j + 1 < n and command[j + 1] == "'":
            wq = "$'"
            j += 2
            continue
        if ch in ("'", '"'):  # a quote span begins (or concatenates)
            wq = ch
            j += 1
            continue
        if ch == "$" and j + 1 < n and command[j + 1] == "(":  # $(…) command sub
            sub: list = []
            j = _command_sub_end(command, j, n, state=sub)  # quote/escape/nesting-aware close
            closed = closed and not sub
            continue
        if ch == "`":  # `…` backtick sub — to the matching backtick (or EOL)
            close = command.find("`", j + 1)
            closed = closed and close != -1
            j = close + 1 if close != -1 else n
            continue
        if ch in _TARGET_STOP:  # unquoted metacharacter ends the word
            break
        j += 1
    if state is not None:
        state.append(closed and wq is None)
    return j


def _word_left_open(word: str) -> bool:
    """Whether the word scanner (:func:`_redirect_target_end`) ran to the end of the
    text INSIDE a quote or a ``$(`` it opened in ``word``: what it swallowed is not one
    word to bash. Read with the scanner's own rules, so the answer is about the span
    it actually consumed."""
    n = len(word)
    i = 0
    while i < n:
        c = word[i]
        if c == "\\":
            i += 2
            continue
        if c in "'\"":
            close = i + 1
            while close < n and word[close] != c:
                close += 2 if c == '"' and word[close] == "\\" else 1
            if close >= n:
                return True
            i = close + 1
            continue
        if word.startswith("$(", i):
            end = _command_sub_end(word, i, n)
            if end >= n and not word.endswith(")"):
                return True
            i = end
            continue
        i += 1
    return False


def word_span(text: str, start: int, *, ansi_c: bool = False) -> tuple[int, int, bool]:
    """One shell word from ``start``: ``(start, end, closed)``, offsets into ``text``.

    A backslash escapes any character, a newline included (a continuation stays in
    the word); quotes and substitutions are part of the word. ``closed`` is False
    when a quote or substitution the word opened never closes, and the word then
    runs to the end of the text."""
    state: list = []
    end = _redirect_target_end(text, start, len(text), ansi_c=ansi_c, nested=True, state=state)
    return start, end, state[0]


def skip_blanks(text: str, i: int) -> int:
    """Index of the first character at or after ``i`` that is not a space, a tab or
    a backslash-newline continuation."""
    n = len(text)
    while i < n:
        if text[i] in " \t":
            i += 1
        elif text.startswith("\\\n", i):
            i += 2
        else:
            break
    return i


# What the segment reader does not model. Where one appears, it cannot say which
# command a word belongs to, so from there to the end of the text it names none: a
# lone `&` (background), `|&`, a subshell or group, a backtick, a comment, and a
# here-doc (`<<`, not the here-string `<<<`), whose body lines are data.
_SEGMENT_UNMODELLED = frozenset("&()`{}#")
# A CLOSED set: a word holding any of these characters may hold an expansion, a
# substitution, a comment or a group (`${x:-a;b}`, `$( # ) )`, an escaped backtick
# inside backticks), whose inner separators this reader cannot place. So the first
# such word ends modelling: from its segment to the end of the text, no command is
# named. This refuses more than bash would, never less, and only a proven command
# word is ever used to exempt anything.
_WORD_UNMODELLED = frozenset("$`#{}()")


def command_words(text: str) -> list[tuple[int, int, str | None]]:
    """``(start, end, word)`` for each command segment of ``text``, in one pass.

    Segments end at an unquoted, unescaped ``;``, newline, ``|``, ``&&`` or ``||``.
    ``word`` is the segment's first word exactly as typed, or None when this
    reader cannot vouch for it: the segment holds a substitution, or a construct
    it does not model starts there (the last segment then runs to the end of the
    text). A redirection's target is never the command word. The first word can
    still be a prefix such as ``FOO=1``, ``2`` (from ``2>err``), ``!`` or
    ``time``; a caller that exempts only a known command reads those as unknown.
    A separator character itself is in no segment.
    """
    n = len(text)
    segments: list[tuple[int, int, str | None]] = []
    seg_start = 0
    first: str | None = None
    i = 0
    while i < n:
        i = skip_blanks(text, i)
        if i >= n:
            break
        if text.startswith(("&&", "||"), i):
            segments.append((seg_start, i, first))
            i += 2
            seg_start, first = i, None
            continue
        ch = text[i]
        if ch in ";\n" or (ch == "|" and not text.startswith("|&", i)):
            segments.append((seg_start, i, first))
            i += 1
            seg_start, first = i, None
            continue
        heredoc = text.startswith("<<", i) and not text.startswith("<<<", i)
        if ch in _SEGMENT_UNMODELLED or ch == "|" or heredoc:
            segments.append((seg_start, n, None))
            return segments
        target = False  # the word below is a redirection's target, never the command
        if ch in "<>":
            while i < n and text[i] in "<>&|":
                i += 1
            i = skip_blanks(text, i)
            if i >= n:
                break
            if text[i] in _SEGMENT_UNMODELLED:  # `>#x`: bash reads a comment there
                segments.append((seg_start, n, None))
                return segments
            target = True
        start = i
        _, i, closed = word_span(text, start, ansi_c=True)
        if i == start or not closed:
            segments.append((seg_start, n, None))
            return segments
        word = text[start:i]
        # `[[` holds `&&` and `||`. Bash removes a backslash-newline before it reads
        # the word, so `[[\<newline>` and `[\<newline>[` open a conditional too.
        if not _WORD_UNMODELLED.isdisjoint(word) or word.replace("\\\n", "") == "[[":
            segments.append((seg_start, n, None))
            return segments
        if first is None and not target:
            first = word
    segments.append((seg_start, n, first))
    return segments


def segment_command_word(
    text: str, pos: int, segments: list[tuple[int, int, str | None]] | None = None
) -> str | None:
    """The command word of the segment that holds ``pos`` (see
    :func:`command_words`), or None. Pass ``segments`` from one
    :func:`command_words` call when looking up many positions in one text."""
    from bisect import bisect_right

    segs = command_words(text) if segments is None else segments
    k = bisect_right(segs, pos, key=lambda seg: seg[0]) - 1
    if k < 0:
        return None
    start, end, word = segs[k]
    return word if start <= pos < end else None
