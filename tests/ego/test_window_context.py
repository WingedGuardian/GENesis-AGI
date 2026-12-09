"""Continuous context deltas and the structured-history boundary."""

from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest

from genesis.db.crud import ego, observations
from genesis.db.schema import create_all_tables
from genesis.ego.compaction import CompactionEngine
from genesis.ego.genesis_context import GenesisEgoContextBuilder
from genesis.ego.user_context import UserEgoContextBuilder
from genesis.ego.window_context import context_delta, record_context_receipts, tiered_history

_USER = "user_ego_cycle"
_GENESIS = "genesis_ego_cycle"
_NOW = datetime(2026, 12, 5, tzinfo=UTC)


def test_deltas_include_removed_sections_and_full_refresh_after_compaction():
    initial = [("a", "one"), ("signals", "old signals"), ("b", "two"), ("c", "three")]
    first, hashes = context_delta(initial, {}, full=True)
    assert first == initial
    later = [("a", "one"), ("signals", "new signals"), ("c", "changed")]
    delta, new_hashes = context_delta(later, hashes)
    assert delta == [
        ("c", "changed"), ("b", "Section b is no longer present."),
        ("unchanged_sections", "Unchanged sections: a"),
    ]
    assert set(new_hashes) == {"a", "c"}
    assert context_delta(later, new_hashes, full=True)[0] == later


@pytest.mark.parametrize(
    ("builder_class", "source", "observation_kind", "section"),
    [
        (UserEgoContextBuilder, _USER, "escalation_to_user_ego", "escalations"),
        (GenesisEgoContextBuilder, _GENESIS, "test_issue", "observations"),
    ],
)
async def test_context_joins_exactly_and_only_sent_sections_record_receipts(
    builder_class, source, observation_kind, section,
):
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        await observations.create(
            db, id="fixture", source="fixture", type=observation_kind, content="fixture observation",
            priority="medium", created_at=datetime.now(UTC).isoformat(),
        )
        builder = builder_class(db=db, health_data=None, capabilities=[])
        engine = CompactionEngine(db=db)
        receipts = {}
        sections = await engine.assemble_context_sections(
            context_builder=builder, ego_source=source, receipts=receipts,
        )
        assert receipts[section] == ["fixture"]
        assert (await (await db.execute("SELECT retrieved_count FROM observations")).fetchone())[0] == 0
        await record_context_receipts(db, [("other", "nothing to record")], receipts)
        assert (await (await db.execute("SELECT retrieved_count FROM observations")).fetchone())[0] == 0
        await record_context_receipts(db, sections, receipts)
        assert (await (await db.execute("SELECT retrieved_count FROM observations")).fetchone())[0] == 1
        classic = await engine.assemble_context(context_builder=builder, ego_source=source)
        assert classic == "\n".join(text for _, text in sections)
        assert (await (await db.execute("SELECT retrieved_count FROM observations")).fetchone())[0] == 2


async def _cycle(db, id, days_ago, *, source=_USER, focus_summary=""):
    created_at = (_NOW - timedelta(days=days_ago)).isoformat()
    await ego.create_cycle(
        db, id=id, output_text="private output sentinel", focus_summary=focus_summary,
        created_at=created_at, ego_source=source,
    )
    await db.execute(
        """INSERT INTO ego_cycle_outcomes
               (cycle_id, created_at, focus_type, num_proposals, assessment, perception_rationale)
           VALUES (?, ?, 'proactive', 1, 'private assessment', 'private perception')""",
        (id, created_at),
    )
    await ego.create_proposal(
        db, id=f"p-{id}", action_type="fixture", cycle_id=id, status="approved",
        content="private proposal", rationale="private rationale", ego_source=source,
    )


async def test_history_scopes_sources_uses_structured_tiers_and_caps_prose():
    async with aiosqlite.connect(":memory:") as db:
        db.row_factory = aiosqlite.Row
        await create_all_tables(db)
        await _cycle(db, "recent", 7, focus_summary="own current assessment")
        await _cycle(db, "middle", 30, focus_summary="own old assessment")
        await _cycle(db, "old", 90)
        await _cycle(db, "out-of-range", 91)
        await _cycle(db, "other-ego", 0, source=_GENESIS, focus_summary="other assessment")
        await db.execute(
            "UPDATE ego_cycle_outcomes SET focus_type = 'private focus prose' WHERE cycle_id = 'recent'"
        )
        await ego.create_proposal(
            db, id="foreign-proposal", action_type="fixture", cycle_id="recent",
            status="approved", content="foreign proposal", ego_source=_GENESIS,
        )
        history = await tiered_history(db, _USER, now=_NOW)
        assert "own current assessment" in history
        assert "own old assessment" not in history
        assert "other assessment" not in history
        assert "private" not in history
        assert " · unknown · " in history
        assert "approved=2" not in history
        assert history.count("approved=1") == 3
        assert all(tier in history for tier in ("last 7 days", "days 8–30", "days 31–90"))
        await _cycle(db, "oversize", 0, focus_summary="X" * 6500)
        limited = await tiered_history(db, _USER, now=_NOW)
        assert len(limited) <= 6000
        assert "Omitted for length: days 31–90, days 8–30, last 7 days." in limited
