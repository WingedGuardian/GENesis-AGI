#!/usr/bin/env python3
"""Email leak scan: which rows hold a personal address.

The one home of the address pattern, its allowlist and the excluded paths, shared
by the tip and history halves of ``scripts/ci/leak_scan.sh email`` so the two
cannot drift.

Each question is asked about ONE thing. An address is judged by itself, so an
allowed address elsewhere on the row clears nothing. A path is excluded only
when it starts with a listed directory, so a directory that merely shares a name
with one is read. (The row-wide filters this replaces let a path named like an
allowed address, or an allowed address on the same line, hide a personal one.)

stdin, as bytes, one row per line:
  --tip      ``path<NUL>line<US>content``: ripgrep's rows with ``--null`` and its
             field separator set to the unit separator (0x1f), for every line
             holding an ``@``. The NUL ends the path because no path can hold
             one: a directory name carrying a newline and the other separator
             could otherwise spell a row whose path field reads as excluded.
  --history  ``path:commit:content``: the rows ``leak_scan_added_lines.py
             --with-paths`` prints. Only rows under the scan roots, and commit
             messages (``COMMIT_MESSAGE:<commit>:...``), are read.

stdout: ``path:location`` for each row that holds at least one address not on the
allowlist, in a path that is not excluded (the history half also reads the path
itself for one). Never the address: CI logs are public.

Exit: 0 rows read (with or without findings) / 2 usage, or a row that cannot be
split into its fields (the caller treats any nonzero exit as "the scan did not
run", never as a clean one).
"""

from __future__ import annotations

import re
import sys

#: The address pattern. Its repeats are bounded (the length limits of RFC 5321)
#: so a row cannot make the search quadratic: MEASURED, the unbounded form took
#: 2.7 s on one 40,000-character run of letters before an "@", the bounded one
#: 0.01 s. The bounds change the verdict only for text that is not an address:
#: a domain part longer than 255 characters is no longer matched. A longer local
#: part still matches on its last 64 characters, so it is reported, never
#: mistaken for one of the short allowed ones.
EMAIL = re.compile(rb"[a-zA-Z0-9._%+-]{1,64}@[a-zA-Z0-9.-]{1,255}\.[a-zA-Z]{2,63}")

#: Local parts that mark a no-reply mailbox, at any domain.
ALLOWED_LOCAL_PARTS = frozenset({b"noreply", b"no-reply"})
#: Whole addresses that are public or local by construction.
ALLOWED_ADDRESSES = frozenset(
    {
        b"backup@genesis.local",
        b"feedback@anthropic.com",
        b"support@anthropic.com",
    }
)
#: Whole domains: the documentation domains of RFC 2606, and the service
#: domains whose addresses are role mailboxes (``git@github.com``).
ALLOWED_DOMAINS = frozenset(
    {
        b"example.com",
        b"example.org",
        b"example.net",
        b"claude.com",
        b"github.com",
        b"gitlab.com",
        b"sentry.com",
        b"grafana.com",
        b"slack.com",
        b"discord.com",
    }
)
#: Top-level names reserved for examples and tests (RFC 2606, RFC 6761).
RESERVED_TLDS = frozenset({b"test", b"invalid", b"example", b"localhost"})
#: ``user@1000.service``: a systemd user unit name, which the pattern matches.
SYSTEMD_USER_UNIT = re.compile(rb"user@[0-9]+\.service")

#: Directories the scan does not report from, each a literal prefix of the path.
#: Listed one by one on purpose: a pattern such as "any directory named vendor"
#: would also cover a directory someone adds tomorrow.
EXCLUDED_DIRECTORIES = (
    # Vendored third-party web assets, with their upstream authors' addresses.
    b"src/genesis/dashboard/webui/vendor/",
)

#: What the history half reads: the tip scan's roots, and commit messages.
HISTORY_PREFIXES = (b"src/", b"config/", b"scripts/", b".github/", b"COMMIT_MESSAGE:")

MODES = ("--tip", "--history")


def fields(row: bytes, mode: str) -> tuple[bytes, bytes, bytes]:
    """A row's ``(path, location, content)``. Raises ``ValueError`` when the row
    does not have them, which stops the scan."""
    if mode == "--tip":
        path, nul, rest = row.partition(b"\0")
        location, separator, content = rest.partition(b"\x1f")
        complete = bool(nul and separator)
    else:
        parts = row.split(b":", 2)
        complete = len(parts) == 3
        path, location, content = parts if complete else (b"", b"", b"")
    if not complete:
        raise ValueError("a row does not have its path, location and content fields")
    return path, location, content


def allowed(address: bytes) -> bool:
    """Whether ``address`` alone is one the scan does not report."""
    local, _, domain = address.partition(b"@")
    return (
        local in ALLOWED_LOCAL_PARTS
        or address in ALLOWED_ADDRESSES
        or domain in ALLOWED_DOMAINS
        or domain.rsplit(b".", 1)[-1] in RESERVED_TLDS
        or SYSTEMD_USER_UNIT.fullmatch(address) is not None
    )


def excluded(path: bytes) -> bool:
    return path.startswith(EXCLUDED_DIRECTORIES)


def findings(rows: list[bytes], mode: str) -> list[bytes]:
    """``path:location`` for each row with a reportable address.

    Raises ``ValueError`` for a row that does not have its three fields."""
    out: list[bytes] = []
    for row in rows:
        if not row:
            continue
        if mode == "--history" and not row.startswith(HISTORY_PREFIXES):
            continue
        path, location, content = fields(row, mode)
        if excluded(path):
            continue
        addresses = EMAIL.findall(content)
        if mode == "--history":
            # The history half has always reported a file NAMED after an
            # address (its old filter read the whole row). The tip half never
            # did, and an image named with a retina suffix (an at-sign, then
            # 2x.png) would read as one there.
            addresses += EMAIL.findall(path)
        if any(not allowed(address) for address in addresses):
            out.append(path + b":" + location)
    return out


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in MODES:
        print("usage: leak_scan_email_rows.py --tip | --history", file=sys.stderr)
        return 2
    # Bytes, split on b"\n" only: a row can hold any other byte (the tip scan
    # reads files as text whatever they are).
    rows = sys.stdin.buffer.read().split(b"\n")
    try:
        hits = findings(rows, args[0])
    except ValueError as exc:
        print(f"::error::email scan: {exc}. Failing closed.", file=sys.stderr)
        return 2
    # Bytes out as well: a path need not be valid UTF-8, and the place is printed
    # exactly as it was read.
    sys.stdout.buffer.write(b"".join(hit + b"\n" for hit in hits))
    return 0


if __name__ == "__main__":
    sys.exit(main())
