"""The checkout's HEAD reflog, read under ``scripts/lib/serving_commit.py``'s trust rules.

One seam for every in-process question of the form "which commits has HEAD held
since T": the graph census (``memory/graph_census.py``) and the alias-text
repair's cutoff (``memory/alias_repair.py``). The rules themselves live in
``serving_commit.py``, the stdlib-only file the deploy scripts run under the
system python; this module loads that same file from the tree this code runs
from, so the rules keep one home, and exposes them through public names:

- ``read(repo)``: the reflog text, git's expiry cutoff for unreachable entries
  and the reader, as a ``HeadReflog``; ``None`` when any of the three cannot be
  had (reader not loadable, reflog unreadable, expiry setting unreadable).
  Callers treat ``None`` as "the reflog cannot say".
- ``HeadReflog.moves()``: every move, ``(old, new, unix seconds)``, oldest first.
- ``HeadReflog.held_since(start, head)``: the commit HEAD held at ``start``, then
  each commit a later move left it at, trusted only under the reader's rules
  (unbroken chain to HEAD, ``start`` newer than the expiry cutoff, no move in
  ``start``'s second, no clock step back across it).
- ``ReflogUnknown``: every refusal of the reader, under one public type.

Reads never take ``index.lock`` (``--no-optional-locks``), so an hourly census
cannot collide with a deploy's pull on the live checkout.
"""

from __future__ import annotations

import importlib.util
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

logger = logging.getLogger(__name__)

#: git's default for gc.reflogExpireUnreachable when the setting is unset.
DEFAULT_UNREACHABLE_EXPIRY_S = 30 * 86400


class ReflogUnknown(Exception):
    """The reflog cannot say which commits HEAD held (the reader's refusal)."""


@dataclass(frozen=True)
class HeadReflog:
    """A HEAD reflog's text with the expiry cutoff it is trusted against."""

    text: str
    #: Unix seconds before which git may have expired unreachable entries
    #: (0 when they never expire).
    expiry: int
    reader: ModuleType = field(repr=False)

    def moves(self) -> list[tuple[str, str, int]]:
        """Every move as ``(old, new, unix seconds)``, oldest first."""
        try:
            return self.reader._moves(self.text)
        except self.reader._Unknown as exc:
            raise ReflogUnknown(str(exc)) from exc

    def held_since(self, start: int, head: str) -> list[str]:
        """The commit HEAD held at ``start``, then every commit a later move left it at."""
        try:
            return self.reader._since_boot(self.text, start, head, self.expiry)
        except self.reader._Unknown as exc:
            raise ReflogUnknown(str(exc)) from exc


def _git(repo: Path, *args: str) -> tuple[int, str]:
    from genesis.observability.git_health import _CHEAP_TIMEOUT_S, _run_git

    rc, out, _ = _run_git(repo, "--no-optional-locks", *args, timeout=_CHEAP_TIMEOUT_S)
    return rc, out


def _reader_path() -> Path:
    from genesis.env import repo_root

    return repo_root() / "scripts" / "lib" / "serving_commit.py"


def load_reader() -> ModuleType | None:
    """``serving_commit.py`` from the tree this code runs from; ``None`` if it
    cannot be loaded."""
    path = _reader_path()
    try:
        spec = importlib.util.spec_from_file_location("genesis._serving_commit", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:
        logger.warning("serving_commit reader not loadable at %s", path, exc_info=True)
        return None


def expiry_cutoff(repo: Path) -> int | None:
    """Unix seconds before which git may have expired unreachable reflog entries
    (as ``scripts/lib/deploy_status.sh`` computes it); ``None`` if unreadable."""
    rc, out = _git(repo, "config", "--type=expiry-date", "gc.reflogExpireUnreachable")
    if rc == 0:
        try:
            return int(out.strip())
        except ValueError:
            return None
    if rc == 1:  # unset: git's 30-day default
        return int(time.time()) - DEFAULT_UNREACHABLE_EXPIRY_S
    return None


def reflog_text(repo: Path) -> str | None:
    """The text of ``repo``'s HEAD reflog; ``None`` if it cannot be read."""
    rc, git_dir = _git(repo, "rev-parse", "--absolute-git-dir")
    if rc != 0:
        return None
    try:
        return (Path(git_dir.strip()) / "logs" / "HEAD").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return None


def read(repo: Path) -> HeadReflog | None:
    """``repo``'s HEAD reflog under the reader's rules; ``None`` when the reader,
    the reflog or the expiry setting cannot be had."""
    reader, text, expiry = load_reader(), reflog_text(repo), expiry_cutoff(repo)
    if reader is None or text is None or expiry is None:
        return None
    return HeadReflog(text, expiry, reader)
