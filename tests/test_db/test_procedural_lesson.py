"""The lesson columns on procedural_memory: storage, migration and listing."""

import json

from genesis.db.crud import procedural

_COMMON = dict(
    task_type="deploy",
    principle="launch deploys detached",
    steps=["detach it"],
    tools_used=["Bash"],
    context_tags=["deploy"],
    created_at="2026-01-01T00:00:00",
)
_SPEC = {"patterns": [r"\bupdate\.sh\b"], "repeat": "session"}
_LESSON = {
    "authored_via": "mcp",
    "authored_in": "foreground",
    "origin": "first_party",
    "reviewed": False,
    "authored_at": "2026-10-13T00:00:00+00:00",
}


async def _columns(db) -> set[str]:
    cursor = await db.execute("PRAGMA table_info(procedural_memory)")
    return {row[1] for row in await cursor.fetchall()}


async def test_create_round_trips_both_columns(db):
    await procedural.create(db, id="l1", trigger_spec=_SPEC, lesson=_LESSON, **_COMMON)
    row = await procedural.get_by_id(db, "l1")
    assert json.loads(row["trigger_spec"]) == _SPEC
    assert json.loads(row["lesson"]) == _LESSON


async def test_an_ordinary_row_leaves_both_columns_null(db):
    await procedural.create(db, id="p1", **_COMMON)
    row = await procedural.get_by_id(db, "p1")
    assert row["trigger_spec"] is None
    assert row["lesson"] is None


async def test_update_serializes_both_columns(db):
    await procedural.create(db, id="l2", **_COMMON)
    await procedural.update(db, "l2", trigger_spec=_SPEC, lesson=_LESSON)
    row = await procedural.get_by_id(db, "l2")
    assert json.loads(row["trigger_spec"]) == _SPEC
    assert json.loads(row["lesson"]) == _LESSON


async def test_upsert_writes_both_and_keeps_them_when_omitted(db):
    await procedural.upsert(db, id="l3", trigger_spec=_SPEC, lesson=_LESSON, **_COMMON)
    # A later upsert that does not carry them must not wipe them.
    await procedural.upsert(db, id="l3", **_COMMON)
    row = await procedural.get_by_id(db, "l3")
    assert json.loads(row["trigger_spec"]) == _SPEC
    assert json.loads(row["lesson"]) == _LESSON
    # One that does carry them replaces them.
    reviewed = {**_LESSON, "reviewed": True}
    await procedural.upsert(db, id="l3", lesson=reviewed, **_COMMON)
    row = await procedural.get_by_id(db, "l3")
    assert json.loads(row["lesson"])["reviewed"] is True


async def test_list_lessons_is_unbounded_and_skips_deprecated(db):
    for i in range(105):
        await procedural.create(db, id=f"lesson-{i}", lesson=_LESSON, **_COMMON)
    await procedural.create(db, id="earned", **_COMMON)
    await procedural.create(db, id="retired", lesson=_LESSON, **_COMMON)
    await procedural.update(db, "retired", deprecated=1)
    await procedural.create(db, id="held", lesson=_LESSON, **_COMMON)
    await procedural.quarantine(db, "held")
    ids = {row["id"] for row in await procedural.list_lessons(db)}
    assert len(ids) == 105
    assert not {"earned", "retired", "held"} & ids
    every = {row["id"] for row in await procedural.list_lessons(db, include_quarantined=True)}
    assert every == ids | {"held"}


async def test_list_promotion_candidates_matches_the_old_union(db):
    """Same population as list_active(lessons=False, limit=None) + list_lessons.

    The promoter read this union unbounded; the narrow replacement must not
    drop or add a candidate (#4960 acceptance: preserve the population).
    """
    for i in range(3):
        await procedural.create(db, id=f"earned-{i}", **_COMMON)
    for i in range(2):
        await procedural.create(db, id=f"lesson-cand-{i}", lesson=_LESSON, **_COMMON)
    await procedural.create(db, id="retired-earned", **_COMMON)
    await procedural.update(db, "retired-earned", deprecated=1)
    await procedural.create(db, id="retired-lesson", lesson=_LESSON, **_COMMON)
    await procedural.update(db, "retired-lesson", deprecated=1)
    await procedural.create(db, id="held-earned", **_COMMON)
    await procedural.quarantine(db, "held-earned")
    await procedural.create(db, id="held-lesson", lesson=_LESSON, **_COMMON)
    await procedural.quarantine(db, "held-lesson")

    expected = {
        row["id"]
        for row in await procedural.list_active(db, lessons=False, limit=None)
    } | {row["id"] for row in await procedural.list_lessons(db)}
    got = {row["id"] for row in await procedural.list_promotion_candidates(db)}
    assert got == expected == {
        "earned-0", "earned-1", "earned-2", "lesson-cand-0", "lesson-cand-1",
    }


async def test_list_promotion_candidates_projects_only_promoter_columns(db):
    """No embedding blob, no steps/principle: hauling those was the #4960 cost."""
    await procedural.create(db, id="blobbed", principle_embedding=b"\x00" * 4096, **_COMMON)
    (row,) = await procedural.list_promotion_candidates(db)
    assert set(row) == {
        "confidence", "id", "task_type", "activation_tier", "success_count",
        "failure_count", "failure_modes", "promotion_history", "draft",
        "invocation_count", "tool_trigger", "lesson",
    }
    assert "principle_embedding" not in row
    assert "steps" not in row


async def test_list_promotion_candidates_uses_the_covering_index(db):
    """The read must stay index-only; a plan regression to SCAN re-opens #4960."""
    sql = (
        "SELECT confidence, id, task_type, activation_tier, success_count, "
        "failure_count, failure_modes, promotion_history, draft, "
        "invocation_count, tool_trigger, lesson FROM procedural_memory "
        "WHERE deprecated = 0 AND quarantined = 0 ORDER BY confidence DESC"
    )
    cursor = await db.execute(f"EXPLAIN QUERY PLAN {sql}")
    details = [row[3] for row in await cursor.fetchall()]
    assert any(
        "USING COVERING INDEX idx_procedural_promotion_candidates" in detail
        for detail in details
    ), details


async def test_the_migration_adds_the_columns_to_an_older_table(db):
    from genesis.db.schema._migrations import _migrate_add_columns

    # An older table predates the promotion-candidate index too: SQLite
    # refuses to drop a column an index references, and that index (#4960)
    # covers lesson, so drop it first to simulate the pre-lesson schema.
    await db.execute("DROP INDEX IF EXISTS idx_procedural_promotion_candidates")
    await db.execute("ALTER TABLE procedural_memory DROP COLUMN trigger_spec")
    await db.execute("ALTER TABLE procedural_memory DROP COLUMN lesson")
    assert not {"trigger_spec", "lesson"} & await _columns(db)
    await _migrate_add_columns(db)
    assert {"trigger_spec", "lesson"} <= await _columns(db)
    # Idempotent: a second run leaves the table as it is.
    await _migrate_add_columns(db)
    assert {"trigger_spec", "lesson"} <= await _columns(db)
