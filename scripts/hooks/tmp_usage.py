#!/usr/bin/env python3
"""One measurement for a ~/tmp entry, shared by both ends of the receipt.

The SessionStart snapshot (``genesis_tmp_snapshot.py``) and the SessionEnd diff
(``genesis_session_end.py``) must measure an entry the SAME way, or their two
numbers are not comparable: a directory measured by its own metadata size at
start (60 bytes on the probe that found this) and by its contents at end
(101 MiB) reads as growth the session never made -- and measured the other way
round, a large directory is invisible in the receipt. Issue #2651's
large-directory acceptance criterion is exactly this case, so both scans import
this function.

``stat().st_size`` on a directory is the size of the directory ENTRY, not of the
files inside it, so directories are walked. The walk does not follow symlinks
(a link cycle cannot trap it, and a link target is not double-counted), and it
is BOUNDED because both callers run inside hooks with a hard time budget: after
``_MAX_ENTRIES`` visited entries the walk stops, so the number reported for a
pathological tree is a lower bound rather than a hang. Unreadable entries count
as zero -- an advisory receipt must never fail a session.

The bound is on the WHOLE scan, not on each top-level entry separately: callers
scanning all of ~/tmp pass ONE shared :class:`WalkBudget` to every
:func:`entry_size` call, so many top-level entries cannot multiply the budget.
A lone ``entry_size`` call (no budget passed) gets a fresh budget, which keeps
the old single-entry bound.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

_MAX_ENTRIES = 20_000
#: Top-level names read before a scan gives up on ~/tmp (see ``list_top_level``).
_MAX_LISTED = 100_000


class WalkBudget:
    """Shared visited-entry budget for one whole ~/tmp scan.

    Pass one instance to every ``entry_size`` call in a scan. Each visited
    entry -- a top-level entry itself, plus every directory entry found while
    walking it -- spends one unit, so a scan stops after ``_MAX_ENTRIES``
    visited entries in TOTAL, however many top-level entries ~/tmp has.
    """

    def __init__(self, max_entries: int | None = None) -> None:
        self.remaining = _MAX_ENTRIES if max_entries is None else max_entries

    @property
    def exhausted(self) -> bool:
        return self.remaining <= 0

    def consume(self, count: int = 1) -> bool:
        """Spend ``count`` units; return False when the budget is exhausted."""
        if self.remaining <= 0:
            return False
        self.remaining = max(0, self.remaining - count)
        return True


def measure_entry(path: Path, budget: WalkBudget | None = None) -> tuple[int, bool]:
    """Return ``(bytes, complete)`` for ``path`` under ``budget``.

    ``complete`` is ``True`` only when the measurement was not cut short by
    ``budget`` exhaustion or an unreadable top-level stat. Callers comparing
    start and end snapshots must stay silent about entries that were not
    measured completely at both ends.
    """
    if budget is None:
        budget = WalkBudget()
    if not budget.consume():
        return 0, False
    try:
        st = path.stat()
    except OSError:
        return 0, False
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size, True
    total = 0
    complete = True
    stack = [path]
    while stack:
        if budget.exhausted:
            complete = False
            break
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if not budget.consume():
                        complete = False
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
        if not complete:
            break
    return total, complete


def list_top_level(directory: Path) -> tuple[list[os.DirEntry], bool]:
    """``directory``'s entries sorted by name, or ``([], False)`` past ``_MAX_LISTED``.

    Listing a directory is work too: ``sorted(iterdir())`` reads every name and
    builds a ``Path`` for each before the walk budget is consulted. Names are
    read lazily with ``os.scandir`` and the listing stops once more than
    ``_MAX_LISTED`` exist, returning nothing. No partial listing is offered,
    because directory order is arbitrary: the two ends of a receipt would
    measure different subsets. Under the cap the ``DirEntry`` objects are kept,
    sorted by their name strings, so callers read each entry's type from the
    listing instead of a further stat (MEASURED: 100,000 FIFOs went from 9.3 s
    with ``Path`` objects to 0.17 s this way). Raises OSError when the directory
    cannot be read, as ``iterdir`` does.
    """
    found: list[os.DirEntry] = []
    with os.scandir(directory) as it:
        for entry in it:
            if len(found) >= _MAX_LISTED:
                return [], False
            found.append(entry)
    found.sort(key=lambda e: e.name)
    return found, True


def entry_size(path: Path, budget: WalkBudget | None = None) -> int:
    """Bytes held by ``path``: a file's size, or the sum of a directory's contents.

    With a shared ``budget`` the walk stops when that budget is spent (the
    caller bounds the whole scan); without one it gets a fresh
    ``_MAX_ENTRIES`` budget, bounding this single entry as before.
    """
    size, _complete = measure_entry(path, budget)
    return size
