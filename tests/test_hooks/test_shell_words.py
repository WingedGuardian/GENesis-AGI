"""The shared shell word reader (``scripts/hooks/shell_words.py``).

Offsets are into the original text; the cases are the shapes the credential-flag
rework spec names (continuations, escapes, quotes, an escaped ``:``, a quoted
``;``). A real-bash oracle checks the span boundaries for the cases with no
substitution, so ``eval`` runs nothing.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tests.conftest import private_module

HOOKS = Path(__file__).resolve().parents[2] / "scripts" / "hooks"
sw = private_module("_test_shell_words", HOOKS / "shell_words.py")


@pytest.mark.parametrize(
    "text, word, closed",
    [
        ("two\\ words next", "two\\ words", True),  # an escaped space stays in the word
        ("ab\\\ncd next", "ab\\\ncd", True),  # a continuation stays in the word
        ("'a b' next", "'a b'", True),
        ('"a \\" b" next', '"a \\" b"', True),  # \" inside double quotes
        ("alice\\:SECRET h", "alice\\:SECRET", True),  # an escaped colon
        ("'X: ;rsync x' -u", "'X: ;rsync x'", True),  # a quoted ;
        ("pre'mid'\"x\"post tail", "pre'mid'\"x\"post", True),  # concatenated quotes
        ("$(echo a b) next", "$(echo a b)", True),
        ("`echo a b` next", "`echo a b`", True),
        ("value;next", "value", True),
        ("'never closes", "'never closes", False),
        ('"never closes', '"never closes', False),
        ("$(never closes", "$(never closes", False),
        ("`never closes", "`never closes", False),
    ],
)
def test_word_span(text, word, closed):
    start, end, is_closed = sw.word_span(text, 0)
    assert (start, text[start:end], is_closed) == (0, word, closed)


def test_word_span_starts_where_it_is_told_and_offsets_stay_in_the_original():
    text = "curl -u alice\\:pw host"
    start, end, closed = sw.word_span(text, 8)
    assert text[start:end] == "alice\\:pw" and closed


def test_ansi_c_quoting_is_read_only_when_asked():
    text = "$'it\\'s a' tail"
    assert sw.word_span(text, 0, ansi_c=True)[1] == len("$'it\\'s a'")
    # The guards' default is unchanged: the plain-quote reading ends earlier.
    assert sw.word_span(text, 0)[1] != len("$'it\\'s a'")


@pytest.mark.parametrize(
    "text, i, expected",
    [
        ("   x", 0, 3),
        ("\t \\\n  x", 0, 6),  # a continuation is a blank between words
        ("x", 0, 0),
        ("  ", 0, 2),
        ("\\x", 0, 0),  # an escape that is not a newline is a word
    ],
)
def test_skip_blanks(text, i, expected):
    assert sw.skip_blanks(text, i) == expected


@pytest.mark.parametrize(
    "text, at, expected",
    [
        ("rsync -a src host:/dst", "host", "rsync"),
        ("echo hi; rsync -a host:/d", "host", "rsync"),
        ("echo hi && scp f host:/d", "host", "scp"),
        ("echo hi || scp f host:/d", "host", "scp"),
        ("echo hi | scp f host:/d", "host", "scp"),
        ("echo hi\nrsync host:/d", "host", "rsync"),
        # The round-1 shape: the ; is quoted, so the segment is curl's.
        ("curl -H 'X: ;rsync x' -u a:/SECRET", "a:/", "curl"),
        ('curl -H "X: ;rsync x" -u a:/SECRET', "a:/", "curl"),
        ("curl -H X:\\;rsync -u a:/SECRET", "a:/", "curl"),
        # A redirection's target is never the command word.
        (">out rsync host:/d", "host", "rsync"),
        ("< in scp f host:/d", "host", "scp"),
    ],
)
def test_segment_command_word(text, at, expected):
    assert sw.segment_command_word(text, text.index(at)) == expected


@pytest.mark.parametrize(
    "text",
    [
        "echo & rsync host:/d",  # background
        "echo |& rsync host:/d",
        "(rsync host:/d)",
        "{ rsync host:/d; }",
        "`echo` rsync host:/d",
        "# rsync host:/d",
        "'never closes rsync host:/d",
        # A here-doc body is data: its lines are no commands.
        "cat <<EOF\nrsync -e x host:/d .\nEOF\n",
        "cat<<'EOF'\nscp f host:/d\nEOF",
        # A position inside a substitution belongs to the nested command.
        "rsync -a $(curl -u alice:x host:/y) h:/z",
        "rsync -a `curl host:/y` h:/z",
        "rsync -a <(curl host:/y) h:/z",
        # A redirection target that never closes.
        'rsync SECRET host:/x > "out',
        # `#` where a redirection's target starts is a comment to bash.
        "echo hi >#x; rsync host:/d",
        # A substitution inside double quotes keeps its own quotes.
        'echo "$(printf "%s" "x;scp -u alice:/host;echo y")"',
        # A parameter expansion, a comment inside a substitution, and an escaped
        # backtick inside backticks all hold separators this reader cannot place.
        "echo ${x:-a;scp -u alice:/host;echo y}",
        "[[ -n x && scp == host:/d ]]",
        # A continuation inside or right after `[[` still opens a conditional.
        "[[\\\n -n x && scp == host:/d ]]",
        "[\\\n[ -n x && scp == host:/d ]]",
        "echo hi; [[\\\n -n x && scp == host:/d ]]",
        'echo "${x:-"a;scp -u alice:/host;echo y"}"',
        "echo x$(echo # )\nscp f host:/d\n)",
        "echo x`echo \\`printf x\\`;scp f host:/d;echo y`",
    ],
)
def test_segment_command_word_refuses_what_it_does_not_model(text):
    """A caller exempts a value only for a PROVEN command, so a construct this
    reader does not model must read as unknown, never as some command."""
    assert sw.segment_command_word(text, text.index("host")) is None


@pytest.mark.parametrize(
    "text",
    [
        ">| rsync curl -u alice:/host",
        ">& rsync curl -u alice:/host",
        ">|rsync curl -u alice:/host",
        "> \\\nrsync curl -u alice:/host",
    ],
)
def test_every_redirect_operator_makes_the_next_word_its_target(text):
    """`>|`, `>&` and a continuation before the target: the target is `rsync`, a
    filename, and the command is curl (bash runs it so, verified)."""
    assert sw.segment_command_word(text, text.index("alice")) == "curl"


def test_a_substitution_in_double_quotes_is_one_word():
    text = 'tool "$(printf "%s" x)" next'
    start, end, closed = sw.word_span(text, 5)
    assert text[start:end] == '"$(printf "%s" x)"' and closed


def test_the_guard_parser_uses_this_scanner():
    sp = private_module("_test_shell_words_parser", HOOKS / "shell_parse.py")
    for name in ("_command_sub_end", "_redirect_target_end", "_word_left_open"):
        assert getattr(sp, name).__module__ == "_shell_parse_words", name
    assert sp._TARGET_STOP == sw._TARGET_STOP


_ORACLE_CASES = [
    "two\\ words next",
    "ab\\\ncd next",
    "'a b' next",
    '"a \\" b" next',
    "alice\\:SECRET h",
    "'X: ;rsync x' -u",
    "pre'mid'\"x\"post tail",
    "a\\;b c",
    '"x\'y" z',
]


@pytest.mark.skipif(shutil.which("bash") is None, reason="no bash to compare against")
@pytest.mark.parametrize("text", _ORACLE_CASES)
def test_span_matches_bash(text):
    """The span alone is exactly one bash word, equal to the full text's first word."""
    _, end, _ = sw.word_span(text, 0)
    script = 'eval "set -- $1"; printf "%s\\0" "$#" "$1"'
    whole = subprocess.run(
        ["bash", "-c", script, "_", text], capture_output=True, check=True
    ).stdout
    alone = subprocess.run(
        ["bash", "-c", script, "_", text[:end]], capture_output=True, check=True
    ).stdout
    whole_first = whole.split(b"\0")[1]
    count, first = alone.split(b"\0")[:2]
    assert count == b"1" and first == whole_first


def test_a_here_string_is_not_a_here_doc():
    text = "cat <<< hi; rsync host:/d"
    assert sw.segment_command_word(text, text.index("host")) == "rsync"


def test_command_words_is_one_table_for_every_lookup():
    """PR 2 looks up one position per match, so the table is built once and each
    lookup is a bisect, not a rescan of the text from its start."""
    text = "echo a; " * 2000 + "rsync user:pw@host:/x"
    segments = sw.command_words(text)
    assert len(segments) == 2001
    assert segments[-1][2] == "rsync" and segments[0][2] == "echo"
    assert sw.segment_command_word(text, text.index("user"), segments) == "rsync"
    # A separator character is in no segment.
    assert sw.segment_command_word(text, text.index(";"), segments) is None
