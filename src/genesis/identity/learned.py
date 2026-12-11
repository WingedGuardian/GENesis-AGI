"""The learned layer's files: ``~/.genesis/learned/GLOBAL.md`` and ``DEV.md``.

:func:`render` writes a scope's active learned rules (``db.crud.learned_rules``)
to its file, atomically and 0600 in a 0700 directory, under a fixed header this
code writes and the model never does. Callers run :func:`render_all` after every
committed change, so the file is the store's current state and a reader needs no
database. Rendering runs in ``shadow`` too, so the files can be inspected before
any session reads them.

Each scope has a budget of :data:`BUDGET` UTF-16 units for the whole file, the
unit the session-start hook bills in. The nightly consolidation keeps the rules
under it; if they are over anyway, the render drops the oldest rules first and
keeps the newest that fit (spec §2), says how many it left out in a notice line,
and logs a warning. A rule too big to fit is skipped, not a reason to stop: the
older rules after it still get their chance. It never cuts a rule short.

Renders in one process run one at a time (a module lock around the read, the
compose and the write); the directory's file lock still guards the write.

The reader, :func:`learned_text`, lives in ``identity.learned_read`` so it
imports no database code; it is re-exported here.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

import aiosqlite

from genesis.db.crud import learned_rules
from genesis.identity.learned_read import (
    BUDGET,
    FILES,
    HEADER,
    dir_refused,
    learned_dir,
    learned_text,
    path_for,
)
from genesis.identity.paths import locked, write_atomic
from genesis.identity.steering_size import size

logger = logging.getLogger(__name__)

__all__ = [
    "BUDGET",
    "HEADER",
    "compose",
    "learned_dir",
    "learned_text",
    "path_for",
    "render",
    "render_all",
]

# Serialises the in-process renders: two callers never interleave a read and a write.
_RENDER_LOCK = asyncio.Lock()


def _line(rule: dict) -> str:
    added = (rule.get("created_at") or "")[:10]
    return f"- {rule['rule']} [{rule.get('source') or 'unknown'}; {added}; {rule['id']}]\n"


def _notice(left_out: int) -> str:
    noun = "rule is" if left_out == 1 else "rules are"
    return f"- ({left_out} learned {noun} not shown for size.)\n"


def compose(rules: list[dict]) -> str:
    """The file text for *rules* (oldest first): empty when there are none."""
    if not rules:
        return ""
    lines = [_line(rule) for rule in rules]
    text = HEADER + "".join(lines)
    if size(text) <= BUDGET:
        return text
    kept: list[str] = []  # filled newest first; output stays oldest first
    for line in reversed(lines):
        # The notice is sized for the most rules that could still be left out,
        # and a notice never grows as that number falls, so the result fits.
        notice = _notice(len(lines) - len(kept) - 1)
        if size(HEADER + notice + line + "".join(kept)) <= BUDGET:
            kept.insert(0, line)
    left_out = len(lines) - len(kept)
    logger.warning(
        "learned rules over the %d-unit budget: %d of %d rendered", BUDGET, len(kept), len(lines)
    )
    return HEADER + _notice(left_out) + "".join(kept)


async def render(db: aiosqlite.Connection, scope: str) -> Path | None:
    """Write *scope*'s active rules to its file; return the path, or None when
    the directory is refused (a symlink or not a directory: never followed)."""
    path = path_for(scope)
    directory = path.parent
    if dir_refused(directory):
        return None
    text = compose(await learned_rules.list_active(db, scope))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Through a descriptor that refuses a link: a directory swapped for a symlink
    # since the check fails here instead of having its target's mode changed.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    with locked(directory):
        write_atomic(path, text)
    return path


async def render_all(db: aiosqlite.Connection) -> None:
    """Render every scope after a committed store change; never raises.

    A failed render is logged and leaves the previous file in place: the store
    stays the truth, and the next change renders again.
    """
    async with _RENDER_LOCK:
        for scope in FILES:
            try:
                await render(db, scope)
            except Exception:
                logger.error("learned rules %s file not rendered", scope, exc_info=True)
