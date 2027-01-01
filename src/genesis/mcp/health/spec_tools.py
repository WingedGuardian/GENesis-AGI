"""spec_list: the one read surface for which specs are waiting, building or done.

Read-only. It returns exactly what the Zero-drop tab's spec part shows, from the
same assembler (``session_awareness.spec_list.build_spec_list``), so a session
and the owner looking at the tab read the same list.
"""

from __future__ import annotations

from datetime import UTC, datetime

from genesis.mcp.health import mcp
from genesis.session_awareness.spec_list import STATES


async def _impl_spec_list(db, *, now: datetime, state: str | None = None) -> dict:
    from genesis.session_awareness.spec_list import build_spec_list

    if state is not None and state not in STATES:
        return {"status": "error", "message": f"state must be one of: {', '.join(STATES)}"}
    return await build_spec_list(db, now=now, state=state)


def _db_or_none():
    import genesis.mcp.health_mcp as health_mcp_mod

    _service = health_mcp_mod._service
    return _service._db if _service is not None else None


@mcp.tool()
async def spec_list(state: str | None = None) -> dict:
    """Every spec in the specs folder by state, with its pull requests and plans.

    Call this before answering what is waiting to be built. States, first match
    wins: dropped or superseded; status not readable; draft; unknown (the
    pull-request links cannot be trusted right now: ``links.reason`` says why);
    building (a linked pull request is open); verified; merged, not verified;
    started, PRs closed; approved, not started.

    ``counts`` covers every spec beside the total; ``state`` narrows only the
    ``specs`` listing. ``counts``, ``orphan_spec_names`` and
    ``plans.without_a_listed_spec`` are null when ``specs_complete`` is false: the
    specs folder, or a file in it, could not be read (``unreadable_files`` names
    it), so which files are specs is not known. Also returns the plans that name each spec, plan
    counts, ``Spec:`` names that match no spec, and ``strays``: spec- or
    plan-shaped files outside the specs and plans folders. Read-only.
    """
    db = _db_or_none()
    if db is None:
        return {"status": "unavailable", "message": "DB not initialized"}
    return await _impl_spec_list(db, now=datetime.now(UTC), state=state)
