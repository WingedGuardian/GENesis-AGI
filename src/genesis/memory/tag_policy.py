"""Which memory tags are provenance only: kept on a memory, never searched.

A tag with one of these prefixes says how a memory was made, not what it is
about. The memory store keeps it on the memory's vector payload (so it can be
counted) but leaves it out of the keyword index and the embedding text; query
expansion's tag index and the tag-based wing fallback ignore it too.

- ``obs_tool:`` names the tools behind a session-observer note (spec D7;
  owner ruling 2026-12-27). Its words (read, bash, genesis, health) would
  otherwise match keyword searches for those words, and ``obs_tool:Bash`` is
  on most observer notes.
"""

from __future__ import annotations

UNSEARCHED_TAG_PREFIXES: tuple[str, ...] = ("obs_tool:",)


def searchable_tags(tags: list[str]) -> list[str]:
    """``tags`` without the provenance-only tags, for the keyword index and the
    embedding text."""
    return [t for t in tags if not t.startswith(UNSEARCHED_TAG_PREFIXES)]
