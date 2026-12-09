"""observations.newest_open: the one definition of the row a replacement replaces."""

from __future__ import annotations

from genesis.db.crud import observations

_SRC = "newest_open_test"
_TYPE = "infrastructure_alert"


async def _row(db, id, created_at, *, source=_SRC, type=_TYPE, resolved=False, **kw):
    await observations.create(
        db,
        id=id,
        source=source,
        type=type,
        content=f"row {id}",
        priority="high",
        created_at=created_at,
        **kw,
    )
    if resolved:
        await observations.resolve(db, id, resolved_at=created_at, resolution_notes="test")


async def test_none_when_no_open_row(db):
    assert await observations.newest_open(db, source=_SRC, type=_TYPE) is None
    await _row(db, "a", "2026-12-01T00:00:00+00:00", resolved=True)
    assert await observations.newest_open(db, source=_SRC, type=_TYPE) is None


async def test_newest_by_created_at_then_insertion(db):
    await _row(db, "old", "2026-12-01T00:00:00+00:00")
    await _row(db, "new", "2026-12-02T00:00:00+00:00")
    assert (await observations.newest_open(db, source=_SRC, type=_TYPE))["id"] == "new"
    # Same instant: the later insert wins.
    await _row(db, "tie-1", "2026-12-03T00:00:00+00:00")
    await _row(db, "tie-2", "2026-12-03T00:00:00+00:00")
    assert (await observations.newest_open(db, source=_SRC, type=_TYPE))["id"] == "tie-2"


async def test_ignores_resolved_and_other_source_or_type(db):
    await _row(db, "mine", "2026-12-01T00:00:00+00:00")
    await _row(db, "closed", "2026-12-05T00:00:00+00:00", resolved=True)
    await _row(db, "other-src", "2026-12-05T00:00:00+00:00", source="someone_else")
    await _row(db, "other-type", "2026-12-05T00:00:00+00:00", type="awareness_tick")
    assert (await observations.newest_open(db, source=_SRC, type=_TYPE))["id"] == "mine"


async def test_exclude_id_leaves_that_row_out(db):
    await _row(db, "pred", "2026-12-01T00:00:00+00:00")
    await _row(db, "just-made", "2026-12-02T00:00:00+00:00")
    row = await observations.newest_open(db, source=_SRC, type=_TYPE, exclude_id="just-made")
    assert row["id"] == "pred"
    assert "surfaced_count" in row and "content_hash" in row  # the whole row


async def test_carry_surfacing_copies_from_the_same_row(db):
    await _row(db, "pred", "2026-12-01T00:00:00+00:00")
    await observations.mark_surfaced(db, ["pred"], "2026-12-01T01:00:00+00:00")
    await _row(db, "next", "2026-12-02T00:00:00+00:00")
    assert await observations.carry_surfacing(db, source=_SRC, type=_TYPE, to_id="next")
    row = await observations.get_by_id(db, "next")
    assert row["surfaced_count"] == 1
    assert row["surfaced_at"] == "2026-12-01T01:00:00+00:00"
