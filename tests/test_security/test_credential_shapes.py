"""The shared credential-shape table: parity with the hook scrubber, and portability.

Synthetic inputs only; nothing here is a real credential.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

from genesis.security import credential_shapes as shapes
from tests.conftest import private_module

ROOT = Path(__file__).resolve().parents[2]
TABLE = ROOT / "src" / "genesis" / "security" / "credential_shapes.py"
HOOK = ROOT / "scripts" / "hooks" / "secret_scrub.py"

ALL_SHAPES = shapes.KEY_PREFIX_SHAPES + shapes.STRUCTURED_SHAPES


@pytest.mark.parametrize(
    "ours,hook_name",
    [
        ("KNOWN_KEY_PREFIX_PATTERN", "_KNOWN_KEY_PREFIX_PATTERN"),
        ("STRUCTURED_CREDENTIAL_PATTERN", "_STRUCTURED_CREDENTIAL_PATTERN"),
    ],
)
def test_table_composes_to_the_scrubbers_patterns(ours, hook_name):
    """Until the hook scrubber loads this table, the two copies are held equal
    here: a shape changed in either file alone fails this test."""
    hook = private_module("_shape_parity_secret_scrub", HOOK)
    table_pattern, hook_pattern = getattr(shapes, ours), getattr(hook, hook_name)
    assert table_pattern.pattern == hook_pattern.pattern
    assert table_pattern.flags == hook_pattern.flags


def test_names_are_unique_and_fragments_are_whole_alternatives():
    names = [name for name, _ in ALL_SHAPES]
    assert len(names) == len(set(names))
    assert all(re.fullmatch(r"[a-z][a-z0-9_]*", name) for name in names)
    for name, fragment in ALL_SHAPES:
        # A fragment is one alternative: grouped alone it must compile to the
        # same thing the composed pattern holds, with no flag leaking out.
        assert re.compile("(?:" + fragment + ")").flags == re.compile("x").flags, name


def test_module_is_stdlib_only():
    tree = ast.parse(TABLE.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
    assert imported == {"__future__", "re"}


def test_module_loads_by_path_without_the_genesis_package():
    """A script that cannot import ``genesis`` loads this file by path."""
    probe = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('_shapes_by_path', sys.argv[1])\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "assert mod.KNOWN_KEY_PREFIX_PATTERN.search('x ' + 'nvapi-' + 'a' * 40)\n"
        "assert not any(m == 'genesis' or m.startswith('genesis.') for m in sys.modules)\n"
        "print('loaded', len(mod.KEY_PREFIX_SHAPES), len(mod.STRUCTURED_SHAPES))\n"
    )
    done = subprocess.run(  # noqa: S603 - fixed argv, this interpreter
        [sys.executable, "-I", "-c", probe, str(TABLE)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    expected = f"loaded {len(shapes.KEY_PREFIX_SHAPES)} {len(shapes.STRUCTURED_SHAPES)}"
    assert done.stdout.strip() == expected


def test_no_possessive_quantifiers_in_any_pattern():
    """Possessive quantifiers need Python 3.11; the hook's interpreter can be older."""
    possessive = re.compile(r"(?:\*\+|\?\+|\+\+|\{\d+(?:,\d*)?\}\+)")
    compiled = [obj for obj in vars(shapes).values() if isinstance(obj, re.Pattern)]
    assert len(compiled) == 2  # guard: the check below reads real patterns
    assert not [p.pattern for p in compiled if possessive.search(p.pattern)]
    assert possessive.search(r"[A-Z0-9_]++")  # the detector can see one


def test_the_three_run_shape_keeps_bounded_repeats():
    """Linearity is a property of the shapes, so it is pinned on the shape.

    The JWT shape is three runs joined by dots. With unbounded repeats, every
    start that never completes rescans the rest of the input, which is
    quadratic on ordinary non-matching text (measured beside the scrubber's
    copy). Its three repeats must stay bounded.
    """
    jwt = dict(ALL_SHAPES)["jwt"]
    assert not re.search(r"\{\d+,\}|(?<!\\)[*+]", jwt)
    assert len(re.findall(r"\{\d+,\d+\}", jwt)) == 3


# What may end right before a key with no separator (``ESCAPE_BOUNDARY``). The
# ESC byte and every key below are built from parts.
_ESC = chr(27)
_ESCAPE_PREFIXES = {
    "colour": _ESC + "[31m",
    "colour_256": _ESC + "[38;5;196m",
    "colour_rgb": _ESC + "[38;2;255;0;0m",
    "reset": _ESC + "[0m",
    "erase_line": _ESC + "[2K",
    "erase_bare": _ESC + "[K",
    "colour_as_u_escape": "\\u001b[31m",
    "colour_as_x_escape": "\\x1b[1;32m",
    "colour_as_octal": "\\033[0m",
    "newline_escape": "abc\\n",
    "tab_escape": "\\t",
    "u_escape": "\\u0022",
    "x_escape": "\\x22",
    "percent_escape": "token%3D",
    "percent_space": "a%20",
    "two_char_escape": _ESC + "7",
    "charset_select": _ESC + "(B",
    "octal_escape": "\\033",
    "octal_nul": "\\0",
}
# A key that continues a word, a digit run or an identifier is still not a key.
_CONTROL_PREFIXES = {"word": "abc", "word_digit": "abc1", "identifier": "x_", "hex_run": "deadbeef"}
_KEYS = {
    "openai_compatible": "sk-" + "Qw7" * 9,
    "github": "ghp_" + "a1B" * 12,
    "groq": "gsk_" + "b2C" * 8,
    "aws_access_key": "AKIA" + "Q7" * 8,
}


def _hook():
    return private_module("_escape_anchor_secret_scrub", HOOK)


@pytest.mark.parametrize("prefix", sorted(_ESCAPE_PREFIXES))
@pytest.mark.parametrize("key", sorted(_KEYS))
def test_a_key_right_after_an_escape_is_matched_everywhere(prefix, key):
    """The table, the hook scrubber and the outbound scanner all see a key that an
    escape ends right before (a key printed in colour, or after ``\\n`` in raw
    JSON text). Before the escape boundary, each came back whole."""
    from genesis.security.output_scanner import redact_credentials, scan_outbound

    text = _ESCAPE_PREFIXES[prefix] + _KEYS[key] + " tail"
    assert shapes.KNOWN_KEY_PREFIX_PATTERN.search(text)
    assert _KEYS[key] not in _hook().scrub(text)
    assert not scan_outbound(text).safe
    assert _KEYS[key] not in redact_credentials(text)[0]


@pytest.mark.parametrize("prefix", sorted(_CONTROL_PREFIXES))
@pytest.mark.parametrize("key", sorted(_KEYS))
def test_a_key_continuing_a_word_is_still_not_matched(prefix, key):
    text = _CONTROL_PREFIXES[prefix] + _KEYS[key]
    assert not shapes.KNOWN_KEY_PREFIX_PATTERN.search(text)
    assert _hook().scrub(text) == text
    from genesis.security.output_scanner import scan_outbound

    assert scan_outbound(text).safe


def test_the_escape_boundary_is_a_fragment_not_a_third_pattern():
    """``ESCAPE_BOUNDARY`` is a string the anchor composes, so the table still
    holds exactly its two compiled patterns, and the anchor still starts with
    the plain word-run guard."""
    assert isinstance(shapes.ESCAPE_BOUNDARY, str)
    assert shapes.PREFIX_ANCHOR == (
        "(?=[" + shapes.KEY_FIRST_LETTERS + "])(?:(?<![A-Za-z0-9_])|" + shapes.ESCAPE_BOUNDARY + ")"
    )


def test_the_first_letter_check_admits_every_shape():
    """The lookahead only spares the lookbehinds work; it must never refuse a
    shape. Each shape's own first letter is in the class."""
    for name, fragment in shapes.KEY_PREFIX_SHAPES:
        assert fragment[0] in shapes.KEY_FIRST_LETTERS, name
        assert fragment[0].isalpha(), name  # a literal letter, not a class or escape
