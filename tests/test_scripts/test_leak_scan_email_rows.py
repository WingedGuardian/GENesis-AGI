"""The email leak scan's row filter (`scripts/ci/leak_scan_email_rows.py`).

It decides, for the tip and history halves of the email step alike, which rows
hold a personal address. These tests pin that an address is judged alone, that
an excluded path is an exact directory, and that a row it cannot split stops
the scan instead of passing.

Every address here is synthetic: `personal-domain.org` is not a real mailbox.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import private_module

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "leak_scan_email_rows.py"
_mod = private_module("leak_scan_email_rows_under_test", _SCRIPT)

US = b"\x1f"
PERSONAL = b"someone@personal-domain.org"


@pytest.mark.parametrize(
    "address",
    [
        b"noreply@personal-domain.org",
        b"no-reply@github.com",
        b"backup@genesis.local",
        b"feedback@anthropic.com",
        b"support@anthropic.com",
        b"someone@example.com",
        b"someone@example.org",
        b"someone@example.net",
        b"git@github.com",
        b"someone@host.test",
        b"someone@localhost.invalid",
        b"someone@docs.example",
        b"user@1000.service",
    ],
)
def test_an_allowed_address(address: bytes):
    assert _mod.allowed(address) is True


@pytest.mark.parametrize(
    "address",
    [
        PERSONAL,
        # Each only STARTS or ENDS like an allowed one.
        b"xnoreply@personal-domain.org",
        b"noreply.someone@personal-domain.org",
        b"someone@github.com.personal-domain.org",
        b"someone@notgithub.com",
        b"someone@users.noreply.github.com",
        b"someone@example.com.personal-domain.org",
        b"someone@example.co",
        b"someone@test-personal-domain.org",
        b"someone@test.personal-domain.org",
        b"someone@invalid.org",
        b"backup@genesis.local.org",
        b"support@anthropic.community",
        b"someone@1000.service",
        b"user@1000.services",
    ],
)
def test_an_address_that_only_resembles_an_allowed_one(address: bytes):
    assert _mod.allowed(address) is False


def _tip(path: str, content: bytes, line: int = 1) -> bytes:
    """One tip row as ripgrep prints it: the path, a NUL, the line number, 0x1f,
    the line's text."""
    return path.encode() + b"\x00" + str(line).encode() + US + content


def test_one_personal_address_is_reported_whatever_shares_its_row():
    rows = [
        _tip("src/a.py", b'A = "' + PERSONAL + b'"  # see noreply@github.com', 7),
        _tip("src/b.py", b"git@github.com and someone@example.com"),
        _tip("src/c.py", b"no address on this row, only an @ sign"),
    ]
    assert _mod.findings(rows, "--tip") == [b"src/a.py:7"]


@pytest.mark.parametrize(
    "path",
    [
        "src/noreply@x/a.py",
        "src/team@github.com/a.py",
        "src/x@test/a.py",
    ],
)
def test_a_path_that_reads_like_an_allowed_address_clears_nothing(path: str):
    assert _mod.findings([_tip(path, PERSONAL)], "--tip") == [f"{path}:1".encode()]


@pytest.mark.parametrize(
    ("path", "skipped"),
    [
        ("src/genesis/dashboard/webui/vendor/lib/x.js", True),
        # The same names anywhere else are ordinary directories.
        ("src/vendor/x.js", False),
        ("scripts/tests/t.py", False),
        ("src/genesis/dashboard/webui/vendored/x.js", False),
        ("src/genesis/eval/gauntlet_fixtures/demo/tests/test_x.py", False),
        ("config/src/genesis/dashboard/webui/vendor/x.js", False),
    ],
)
def test_an_excluded_path_is_an_exact_directory(path: str, skipped: bool):
    assert (_mod.findings([_tip(path, PERSONAL)], "--tip") == []) is skipped


def test_the_excluded_directories_are_literal_paths():
    """One listed directory, spelled out: no wildcard that would also cover a
    directory added later."""
    assert _mod.EXCLUDED_DIRECTORIES == (b"src/genesis/dashboard/webui/vendor/",)


def test_a_long_local_part_is_reported_on_its_last_characters():
    """The pattern's repeats are bounded so one long row cannot stall the scan.
    A local part longer than the bound still ends in an address."""
    row = _tip("src/a.py", b"x" * 500 + b"noreply@personal-domain.org")
    assert _mod.findings([row], "--tip") == [b"src/a.py:1"]
    assert all(len(a.partition(b"@")[0]) <= 64 for a in _mod.EMAIL.findall(row))


def test_a_domain_longer_than_a_name_can_be_is_not_an_address():
    """The stated cost of the bound: 300 characters before the first dot of the
    domain is not something mail can be sent to, and is no longer matched."""
    assert _mod.EMAIL.findall(b"someone@" + b"y" * 300 + b".org") == []


def test_history_rows_are_read_only_under_the_scan_roots_and_in_messages():
    rows = [
        b"src/a.py:0123456789ab:" + PERSONAL,
        b"COMMIT_MESSAGE:0123456789ab:contact " + PERSONAL,
        b"docs/guide.md:0123456789ab:" + PERSONAL,
        b"tests/t.py:0123456789ab:" + PERSONAL,
        b"src/genesis/dashboard/webui/vendor/x.js:0123456789ab:" + PERSONAL,
        b"src/tests/t.py:0123456789ab:" + PERSONAL,
        b"",
    ]
    assert _mod.findings(rows, "--history") == [
        b"src/a.py:0123456789ab",
        b"COMMIT_MESSAGE:0123456789ab",
        b"src/tests/t.py:0123456789ab",
    ]


def test_a_row_with_other_bytes_is_still_read():
    row = _tip("src/a.py", b'OWNER = "Jos\xe9 <' + PERSONAL + b'>"\x00')
    assert _mod.findings([row], "--tip") == [b"src/a.py:1"]


def _run(mode: str, data: bytes) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(_SCRIPT), mode], input=data, capture_output=True)


def test_a_path_that_is_not_valid_utf8_is_printed_as_it_was_read():
    cp = _run("--tip", b"src/caf\xe9.py\x004" + US + PERSONAL + b"\n")
    assert cp.returncode == 0
    assert cp.stdout == b"src/caf\xe9.py:4\n"


def test_a_name_cannot_spell_a_row_inside_the_excluded_directory():
    """A directory named with a newline and the separator bytes used to print as
    two rows, the second reading as a file under the excluded directory. The path
    now ends at a NUL, which no name can hold, so the first piece is a row
    without its fields and the scan stops."""
    forged = (
        b"src/x" + US + b"y" + US + b"z\n"
        b"src/genesis/dashboard/webui/vendor/q.py\x001" + US + PERSONAL
    )
    with pytest.raises(ValueError):
        _mod.findings(forged.split(b"\n"), "--tip")
    cp = _run("--tip", forged + b"\n")
    assert cp.returncode == 2
    assert cp.stdout == b""


def test_the_history_half_reports_a_file_named_after_an_address():
    """As it did before this filter existed: a branch that adds a file named
    after a personal address publishes that name. The tip half never judged
    names, where one such as icon@2x.png would read as an address."""
    name = "src/someone@personal-domain.org.md"
    assert _mod.findings([f"{name}:0123456789ab:hello".encode()], "--history") == [
        f"{name}:0123456789ab".encode()
    ]
    assert _mod.findings([_tip(name, b"see git@github.com")], "--tip") == []
    assert _mod.findings([_tip("src/icon@2x.png", b"binary @ bytes")], "--tip") == []


def test_the_command_prints_the_place_and_never_the_address():
    cp = _run("--tip", _tip("src/a.py", PERSONAL, 3) + b"\n")
    assert cp.returncode == 0
    assert cp.stdout == b"src/a.py:3\n"
    assert b"personal-domain" not in cp.stdout + cp.stderr


@pytest.mark.parametrize(
    ("mode", "data"),
    [
        ("--tip", b"src/a.py:1:" + PERSONAL + b"\n"),  # a row without its separators
        ("--tip", b"src/a.py" + US + b"1" + US + PERSONAL + b"\n"),  # no NUL after the path
        ("--tip", b"src/a.py\x001:" + PERSONAL + b"\n"),  # no separator after the line
        ("--history", b"src/a.py-no-fields " + PERSONAL + b"\n"),
    ],
)
def test_a_row_that_cannot_be_split_stops_the_scan(mode: str, data: bytes):
    cp = _run(mode, data)
    assert cp.returncode == 2
    assert cp.stdout == b""
    assert b"personal-domain" not in cp.stderr


@pytest.mark.parametrize("args", [[], ["--tip", "--history"], ["--other"]])
def test_a_wrong_invocation_is_an_error(args: list[str]):
    cp = subprocess.run([sys.executable, str(_SCRIPT), *args], input=b"", capture_output=True)
    assert cp.returncode == 2
