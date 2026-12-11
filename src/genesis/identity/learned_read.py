"""The learned layer's reader: where its files live and what a session gets from them.

Split from ``identity.learned`` so a reader (the session-start hook) imports no
database code: this module needs only the standard library, ``identity.paths``
and, read lazily, the ``learned_rules`` lever. A read or lever error never
raises out of :func:`learned_text`: it reads as "".
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

from genesis.identity.paths import read_regular

logger = logging.getLogger(__name__)

FILES = {"global": "GLOBAL.md", "dev": "DEV.md"}


def learned_dir() -> Path:
    # genesis.env.genesis_home()'s rule, kept here so a reader imports nothing more.
    value = os.environ.get("GENESIS_HOME")
    home = Path(value).expanduser() if value else Path.home() / ".genesis"
    return home / "learned"


def path_for(scope: str) -> Path:
    if scope not in FILES:
        raise ValueError(f"unknown learned-rules scope {scope!r}")
    return learned_dir() / FILES[scope]


def dir_refused(directory: Path) -> bool:
    """True, with a warning, when *directory* is a symlink, a non-directory or
    cannot be checked; False when it is a real directory or absent."""
    try:
        if stat.S_ISDIR(os.lstat(directory).st_mode):
            return False
    except FileNotFoundError:
        return False
    except OSError:
        logger.warning("learned rules directory %s cannot be checked", directory, exc_info=True)
        return True
    logger.warning("learned rules directory %s is a symlink or not a directory", directory)
    return True


def _mode() -> str:
    """The lever's mode, or "" when it cannot be read (an import or config error)."""
    try:
        from genesis.learning import learned_rules_config

        return learned_rules_config.mode()
    except Exception:
        logger.warning("learned_rules lever unreadable — emitting nothing", exc_info=True)
        return ""


def learned_text(scope: str) -> str:
    """The rendered text of *scope* while the lever is ``live``; otherwise "".

    A missing file reads as "" (a fresh install has rendered nothing) and is
    logged at debug; an unreadable one (not UTF-8, a symlink, not a regular
    file, in a symlinked directory) reads as "" and is logged as a warning.
    """
    if _mode() != "live":
        return ""
    path = path_for(scope)
    if dir_refused(path.parent):
        return ""
    try:
        text = read_regular(path)
    except (OSError, UnicodeDecodeError):
        logger.warning("learned rules file %s unreadable — emitting nothing", path, exc_info=True)
        return ""
    if text is None:
        logger.debug("learned rules file %s absent", path)
        return ""
    return text
