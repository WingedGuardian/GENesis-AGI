"""The area:gates note shared by the issue hook and the filing script (owner, 2026-12-16).

Kept out of ``issue_labels`` on purpose: that module is read by the premise-gate
workflow, whose sparse checkout lists every file its script imports, and this note
reads ``review_budget``, which the server gate never needs.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

#: A path-like token in an issue's text; ``_surface_paths`` finds the surface path
#: inside it, so ``./scripts/...`` and a home-prefixed path count too.
_TOKEN = re.compile(r"[\w./~-]+")


def _surface_paths(text: str, prefixes: Iterable[str], files: Iterable[str]) -> set[str]:
    """Every enforcement-hook-surface path named in *text*: a token holding a surface
    prefix or file at its start or right after a ``/``."""
    prefixes, files = tuple(prefixes), frozenset(files)
    found = set()
    for token in _TOKEN.findall(text):
        token = token.rstrip(".")
        for root in (*prefixes, *files):
            at = token.find(root)
            if at == 0 or (at > 0 and token[at - 1] == "/"):
                path = token[at:]
                if path in files or path.startswith(prefixes):
                    found.add(path)
    return found


def gates_note(labels: Iterable[str], title: str, body: str, areas: Iterable[str]) -> str | None:
    """An agent-facing note, never a refusal (owner, 2026-12-16): an issue that names a
    file on the enforcement-hook surface (``review_budget``'s lists, the merge gate's
    own) but carries none of ``areas`` (the caller's ``MAINTAINER_AREAS``) may be
    review-gate work filed where its maintainers-only rule cannot see it. The surface is
    wider than the review gates, so the session decides. Shared by the issue hook and the
    filing script so their notes cannot drift; anything unreadable returns None."""
    try:
        wanted = list(areas)
        if not wanted:
            return None
        folded = {a.casefold() for a in wanted}
        if any(x.casefold() in folded for x in labels):
            return None
        import review_budget  # noqa: PLC0415 - only when the note may be owed

        named = sorted(
            _surface_paths(
                f"{title}\n{body}",
                review_budget.HOOK_SURFACE_PREFIXES,
                review_budget.HOOK_SURFACE_FILES,
            )
        )
    except Exception:  # noqa: BLE001 - a note that cannot be worked out says nothing
        return None
    if not named:
        return None
    more = " and more" if len(named) > 3 else ""
    return (
        f"names {', '.join(named[:3])}{more}, on the enforcement-hook surface, but is not "
        f"filed under `{wanted[0]}`. If this is review-gate work (the review, merge, push, "
        f"commit or PR-open gates or the review tooling), file it under `{wanted[0]}` with "
        "`maintainers-only`: that work never invites outside contributors, and the premise "
        "gate strips an invitation beside it. Otherwise file it as it stands."
    )
