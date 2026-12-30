"""Clean up legacy GitNexus instruction markers without invoking the provider."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from genesis.surplus.jobs._guard import record_failure, record_success

logger = logging.getLogger(__name__)


# Keep the safety net for any older client that bypasses .gitnexusrc.
_GITNEXUS_BLOCK_RE = re.compile(
    r"\n*<!-- gitnexus:start -->.*?<!-- gitnexus:end -->[^\n]*\n?",
    re.DOTALL,
)


def _strip_gitnexus_block(path: Path) -> bool:
    """Remove GitNexus's auto-injected block from a file. Returns True if removed."""
    try:
        text = path.read_text()
    except OSError:
        return False
    stripped = _GITNEXUS_BLOCK_RE.sub("", text)
    if stripped == text:
        return False
    if stripped and not stripped.endswith("\n"):
        stripped += "\n"
    path.write_text(stripped)
    return True


async def run_gitnexus_strip() -> None:
    """Strip GitNexus marker blocks from CLAUDE.md AND AGENTS.md (hourly + startup).

    Retain all hand-curated instructions outside the marker blocks.
    """
    try:
        for name in ("CLAUDE.md", "AGENTS.md"):
            if _strip_gitnexus_block(Path.home() / "genesis" / name):
                logger.info("Stripped GitNexus marker block from %s", name)
        record_success("gitnexus_strip")
    except Exception as exc:
        logger.warning("GitNexus strip failed", exc_info=True)
        record_failure("gitnexus_strip", str(exc))
