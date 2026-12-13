"""Tests for the calibration_status MCP tool (WS-2 P3 cell surface).

The hard requirement under test: thin/unknown cells render escalation
phrasing, NEVER a bare percentage (design §3.4/§4.3).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import aiosqlite
import pytest

from genesis.db.crud import calibration_cells as cc_crud
from genesis.db.schema import create_all_tables

NOW = datetime(2026, 7, 19, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    yield conn
    await conn.close()


def _cell(**overrides) -> dict:
    base = {
        "domain": "outreach.general",
        "action_class": "outreach_send",
        "metric": "reply_received",
        "provenance": "stated",
        "window_days": 90,
        "n": 40,
        "n_mechanical": 40,
        "base_rate": 0.60,
        "mean_confidence": 0.85,
        "brier": 0.2,
        "reliability": 0.05,
        "resolution": 0.01,
        "uncertainty": 0.24,
        "ece": 0.2,
        "shrunk_estimate": 0.62,
        "status": "ok",
    }
    return {**base, **overrides}


async def _run(db, **kwargs):
    svc = MagicMock()
    svc._db = db
    with patch("genesis.mcp.health_mcp._service", svc):
        from genesis.mcp.health.calibration_status import _impl_calibration_status

        return await _impl_calibration_status(**kwargs)


@pytest.mark.asyncio
async def test_unavailable_without_db():
    svc = MagicMock()
    svc._db = None
    with patch("genesis.mcp.health_mcp._service", svc):
        from genesis.mcp.health.calibration_status import _impl_calibration_status

        result = await _impl_calibration_status()
    assert result["status"] == "unavailable"


@pytest.mark.asyncio
async def test_no_data_on_empty_table(db):
    result = await _run(db)
    assert result["status"] == "no_data"
    assert "grading pass" in result["message"]


@pytest.mark.asyncio
async def test_ok_cells_render_percentages(db):
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    result = await _run(db)
    assert result["status"] == "ok"
    assert result["status_counts"] == {"ok": 1, "thin": 0, "unknown": 0}
    (line,) = result["cells_readable"]
    assert "says ~85%" in line and "right 62%" in line and "n=40" in line


@pytest.mark.asyncio
async def test_thin_and_unknown_render_escalation_never_bare_percent(db):
    await cc_crud.replace_cells(
        db,
        [
            _cell(domain="task.deploy", n=14, n_mechanical=14, status="thin"),
            _cell(domain="build", n=3, n_mechanical=3, status="unknown"),
        ],
        now=NOW,
    )
    result = await _run(db)
    by_domain = {line.split("/", 1)[0]: line for line in result["cells_readable"]}
    thin_line = by_domain["task.deploy"]
    unknown_line = by_domain["build"]
    assert "thin sample" in thin_line and "n=14" in thin_line
    assert "calibration unknown" in unknown_line and "escalate to user" in unknown_line
    # the hard requirement: no percentage figure anywhere in those lines
    for line in (thin_line, unknown_line):
        assert re.search(r"\d+%", line) is None, f"bare percentage leaked: {line}"
    # ...and neither is ranked as over/underconfident
    assert result["overconfident_domains"] == []
    assert result["underconfident_domains"] == []


@pytest.mark.asyncio
async def test_over_and_underconfident_ranking_ok_cells_only(db):
    await cc_crud.replace_cells(
        db,
        [
            _cell(domain="outreach.hot", mean_confidence=0.9, shrunk_estimate=0.5),
            _cell(domain="outreach.shy", mean_confidence=0.4, shrunk_estimate=0.7),
            _cell(domain="outreach.fine", mean_confidence=0.6, shrunk_estimate=0.58),
            _cell(
                domain="outreach.thin",
                mean_confidence=0.99,
                shrunk_estimate=0.1,
                n=12,
                status="thin",
            ),
        ],
        now=NOW,
    )
    result = await _run(db)
    over = [d["domain"] for d in result["overconfident_domains"]]
    under = [d["domain"] for d in result["underconfident_domains"]]
    assert over == ["outreach.hot"]  # thin excluded despite its huge gap
    assert under == ["outreach.shy"]


@pytest.mark.asyncio
async def test_domain_filter_and_history(db):
    await cc_crud.replace_cells(
        db,
        [_cell(), _cell(domain="task.deploy", action_class="task_execution", metric="completed")],
        now=NOW,
    )
    await cc_crud.append_history(db, [_cell()], now=NOW)
    result = await _run(db, domain="outreach", include_history=True)
    assert result["cell_count"] == 1
    assert result["cells"][0]["domain"] == "outreach.general"
    assert len(result["history"]) == 1
    # history without a domain filter is refused, not unbounded
    result_all = await _run(db, include_history=True)
    assert result_all["history"] == []
    assert "requires a domain" in result_all["history_note"]


@pytest.mark.asyncio
async def test_tool_lane_cells_render_observed_base_rate(db):
    await cc_crud.replace_cells(
        db,
        [
            _cell(
                domain="tool.Edit",
                action_class="tool_call",
                metric="success_rate",
                provenance="policy_prior",
                n=50,
                n_mechanical=50,
                base_rate=0.9,
                mean_confidence=None,
                brier=None,
                reliability=None,
                resolution=None,
                uncertainty=None,
                ece=None,
                shrunk_estimate=None,
                status="ok",
            )
        ],
        now=NOW,
    )
    result = await _run(db)
    (line,) = result["cells_readable"]
    assert "base rate 90%" in line and "observed only" in line


# ── WS-2 P3 secondary falsifier: stated confidence share ───────────────────
#
# The share is aged against the REAL clock (calibration_status injects no now=),
# so ledger rows are stamped relative to real now via _ago(), never the frozen
# NOW the cells use.


async def _seed_prediction(db, pid, *, provenance="policy_prior", days_ago=0):
    await db.execute(
        "INSERT INTO ledger_predictions (id, created_at, action_class, subject_ref_type,"
        " subject_ref_id, domain, metric, confidence, deadline_at, provenance, predictor)"
        " VALUES (?, ?, 'outreach_send', 'outreach', ?, 'outreach.general',"
        " 'reply_received', 0.5, ?, ?, 'test')",
        (pid, _ago(days_ago), pid, _ago(-1), provenance),
    )
    await db.commit()


async def _stated_share_observations(db, total, stated):
    """All stated-share advisories for one ``(total, stated)`` count pair.

    The id carries a cohort suffix, so tests look advisories up by prefix and
    never hard-code the fingerprint of a fixture cohort.
    """
    cur = await db.execute(
        "SELECT * FROM observations WHERE id LIKE ? ORDER BY id",
        (f"stated_share_low_{total}_{stated}_%",),
    )
    return await cur.fetchall()


@pytest.mark.asyncio
async def test_stated_share_fields_reported(db):
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    await _seed_prediction(db, "p1", provenance="stated")
    await _seed_prediction(db, "p2")
    await _seed_prediction(db, "p3")
    await _seed_prediction(db, "p4")
    result = await _run(db)
    assert result["stated_denominator"] == 4
    assert result["stated_numerator"] == 1
    assert result["stated_share"] == 0.25
    assert result["stated_window_days"] == 28


@pytest.mark.asyncio
async def test_stated_numerator_is_zero_not_none_for_empty_window(db):
    """SUM over an empty window is NULL in SQLite; the surface must report 0."""
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    result = await _run(db)
    assert result["stated_denominator"] == 0
    assert result["stated_numerator"] == 0
    assert result["stated_share"] is None  # no denominator → no share, by design


@pytest.mark.asyncio
async def test_stated_share_empty_window_on_mature_ledger_raises_no_observation(db):
    """Aged-out window: share is None (no denominator), so no falsifier fires.

    The only prediction is the 29-day maturity anchor itself, outside the
    window — the ledger is mature but the window holds no rows.
    """
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    await _seed_prediction(db, "p-old", days_ago=29)
    result = await _run(db)
    assert result["stated_denominator"] == 0
    assert result["stated_numerator"] == 0
    assert result["stated_share"] is None
    assert result["stated_window_mature"] is True
    assert await _stated_share_observations(db, 0, 0) == []


@pytest.mark.asyncio
async def test_stated_share_fields_reported_without_cells(db):
    """The ledger summary is global: a domain with no cells still reports it."""
    await _seed_prediction(db, "p1")
    result = await _run(db)
    assert result["status"] == "no_data"
    assert "No calibration cells" in result["message"]
    assert result["stated_denominator"] == 1
    assert result["stated_numerator"] == 0
    assert result["stated_share"] == 0.0
    assert result["stated_window_days"] == 28


@pytest.mark.asyncio
async def test_stated_share_observation_requires_four_weeks_of_data(db):
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    # A single prediction from today: 0% share, but the ledger is not four
    # weeks old, so this is collection, not a tripped falsifier.
    await _seed_prediction(db, "p1")
    result = await _run(db)
    assert result["stated_share"] == 0.0
    assert result["stated_window_mature"] is False
    assert await _stated_share_observations(db, 1, 0) == []

    # One row older than the window proves the ledger has four weeks of data.
    # It does not count in the window itself, so the counts are unchanged.
    await _seed_prediction(db, "p-old", days_ago=29)
    result = await _run(db)
    assert result["stated_window_mature"] is True
    assert result["stated_denominator"] == 1
    (row,) = await _stated_share_observations(db, 1, 0)
    assert row["resolved"] == 0
    assert row["type"] == "standing_falsifier"
    # Stated explicitly at the write: a read from an external-origin session
    # must not downgrade this fixed ledger-derived advisory's origin.
    assert row["origin_class"] == "first_party"
    # The populated response discloses the one advisory write it can perform.
    assert "standing advisory" in result["note"]
    # the cohort fingerprint surfaces in both the result and the advisory id
    assert result["stated_cohort_fingerprint"]
    assert row["id"].endswith(result["stated_cohort_fingerprint"][:16])


@pytest.mark.asyncio
async def test_stated_share_observation_is_idempotent_and_stays_resolved(db):
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    await _seed_prediction(db, "p-old", days_ago=29)
    await _seed_prediction(db, "p1")
    await _run(db)
    # A second read with the same evidence must not raise IntegrityError.
    await _run(db)
    (row,) = await _stated_share_observations(db, 1, 0)
    # An acknowledged advisory is not re-raised for the same evidence.
    await db.execute("UPDATE observations SET resolved = 1 WHERE id = ?", (row["id"],))
    await db.commit()
    await _run(db)
    (row,) = await _stated_share_observations(db, 1, 0)
    assert row["resolved"] == 1


@pytest.mark.asyncio
async def test_stated_share_advisory_created_at_refreshes_while_unresolved(db):
    """A still-true, unacknowledged advisory must outlive the 48h ego age guard.

    Re-reads refresh ``created_at`` while the row is unresolved; once resolved,
    the stamp is left alone (the row stays resolved and ages out normally).
    """
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    await _seed_prediction(db, "p-old", days_ago=29)
    await _seed_prediction(db, "p1")
    await _run(db)
    (row,) = await _stated_share_observations(db, 1, 0)

    stale = _ago(3)  # three days ago: outside the deep-depth 48h age guard
    await db.execute("UPDATE observations SET created_at = ? WHERE id = ?", (stale, row["id"]))
    await db.commit()
    await _run(db)
    (row,) = await _stated_share_observations(db, 1, 0)
    assert row["created_at"] > stale  # refreshed by the re-read
    assert row["resolved"] == 0

    await db.execute("UPDATE observations SET resolved = 1 WHERE id = ?", (row["id"],))
    await db.commit()
    await db.execute("UPDATE observations SET created_at = ? WHERE id = ?", (stale, row["id"]))
    await db.commit()
    await _run(db)
    (row,) = await _stated_share_observations(db, 1, 0)
    assert row["created_at"] == stale  # resolved rows are not refreshed
    assert row["resolved"] == 1


@pytest.mark.asyncio
async def test_stated_share_disjoint_window_same_counts_raises_new_advisory(db):
    """Reviewer regression: counts alone must not resurrect a resolved advisory.

    Breach (1, 0) → acknowledged → share recovers above 20% → a later,
    DISJOINT window again holds one unstated prediction with the same (1, 0)
    counts. That is new evidence and must surface a NEW unresolved advisory,
    not silently upsert the resolved historical row.

    The real clock cannot be advanced for this surface, so the first cohort's
    rows ageing out of the trailing window is simulated by deleting them;
    the maturity anchor (29d old) stays, exactly as it would in production.
    """
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    await _seed_prediction(db, "p-old", days_ago=29)
    await _seed_prediction(db, "p1")
    await _run(db)
    (first,) = await _stated_share_observations(db, 1, 0)
    assert first["resolved"] == 0
    await db.execute("UPDATE observations SET resolved = 1 WHERE id = ?", (first["id"],))
    await db.commit()

    # Recovery: stated rows lift the share above the 20% floor — no advisory.
    for i in range(4):
        await _seed_prediction(db, f"p-stated-{i}", provenance="stated")
    result = await _run(db)
    assert result["stated_share"] >= 0.2
    (only,) = await _stated_share_observations(db, 1, 0)
    assert only["id"] == first["id"] and only["resolved"] == 1

    # The first cohort ages out of the window; a new unstated prediction
    # leaves the same (1, 0) counts over a disjoint cohort.
    await db.execute("DELETE FROM ledger_predictions WHERE id != 'p-old'")
    await db.commit()
    await _seed_prediction(db, "p-new")
    result = await _run(db)
    assert result["stated_denominator"] == 1
    assert result["stated_numerator"] == 0
    advisories = await _stated_share_observations(db, 1, 0)
    assert len(advisories) == 2
    by_id = {row["id"]: row for row in advisories}
    assert first["id"] in by_id and by_id[first["id"]]["resolved"] == 1
    (new_row,) = [row for row in advisories if row["id"] != first["id"]]
    assert new_row["resolved"] == 0

    # ...and re-reading that new evidence stays idempotent (no third row).
    await _run(db)
    assert len(await _stated_share_observations(db, 1, 0)) == 2


# ── WS-2 P4: earn-back evidence stream ──────────────────────────────────────


async def _seed_autonomy(db, *, category="direct_session", current=2, earned=4):
    await db.execute(
        "INSERT INTO autonomy_state (id, category, current_level, earned_level,"
        " updated_at) VALUES (?, ?, ?, ?, ?)",
        (f"as-{category}", category, current, earned, NOW.isoformat()),
    )
    await db.commit()


def _ago(days: int) -> str:
    """An ``occurred_at`` ``days`` before REAL now — never the frozen ``NOW``.

    The earn-back surface reads its evidence through
    ``crud.autonomy.windowed_counts``, which ages ``occurred_at`` against
    ``datetime.now(UTC)``; ``calibration_status`` never injects a clock, so the
    window always moves with the real calendar. Stamping events with the module's
    frozen ``NOW`` therefore built a time bomb rather than a fixture: events dated
    2026-07-19 sat inside the 45-day window when written and fell out of it on
    2026-09-02, turning the suite red on every open PR at once.

    The rest of this module may keep using ``NOW``, but for TWO different reasons,
    and a new site is safe only if one of them holds:

    * ``replace_cells`` / ``append_history`` take an explicit ``now=``, so their
      timestamps are genuinely frozen rather than merely stamped.
    * ``_seed_autonomy`` stamps ``autonomy_state.updated_at`` by raw INSERT with no
      ``now=`` anywhere in the path — safe only because NOTHING AGES IT:
      ``autonomy_crud.list_all`` is a bare SELECT with no time predicate, and
      ``_earnback_evidence`` reads only category/current_level/earned_level/
      ``last_regression_at`` off that row.

    So "it takes a ``now=``" is NOT this file's invariant; "it is injected OR it is
    never compared to a clock" is. ``autonomy_events.occurred_at`` is the one column
    here that production does age against the live clock, and it is the only one this
    helper stamps.

    (A sibling ``_ago`` in ``tests/test_ledger/test_cells.py`` has the OPPOSITE
    semantics — frozen-relative, ``NOW - delta``. Different module, but do not copy
    one into the other.)
    """
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


async def _seed_events(db, category, *, successes=0, corrections=0, age_days=0, tag="a"):
    for i in range(successes):
        await db.execute(
            "INSERT INTO autonomy_events (id, category, kind, occurred_at)"
            " VALUES (?, ?, 'success', ?)",
            (f"ev-s-{category}-{tag}-{i}", category, _ago(age_days)),
        )
    for i in range(corrections):
        await db.execute(
            "INSERT INTO autonomy_events (id, category, kind, occurred_at)"
            " VALUES (?, ?, 'correction', ?)",
            (f"ev-c-{category}-{tag}-{i}", category, _ago(age_days)),
        )
    await db.commit()


@pytest.mark.asyncio
async def test_earnback_empty_when_nothing_demoted(db):
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    await _seed_autonomy(db, current=4, earned=4)  # not demoted
    result = await _run(db)
    assert result["earnback"] == {"demoted_categories": []}


@pytest.mark.asyncio
async def test_earnback_surfaces_demoted_category_with_windowed_evidence(db):
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    await _seed_autonomy(db, current=2, earned=4)
    await _seed_events(db, "direct_session", successes=30, corrections=1)
    result = await _run(db)
    (entry,) = result["earnback"]["demoted_categories"]
    assert entry["category"] == "direct_session"
    assert entry["current_level"] == 2
    assert entry["earned_level"] == 4
    assert entry["window_successes"] == 30
    assert entry["window_corrections"] == 1
    assert 0.0 < entry["posterior"] <= 1.0
    assert isinstance(entry["evidence_supports_earned"], bool)


@pytest.mark.asyncio
async def test_earnback_counts_only_events_inside_the_window(db):
    """Events older than the 45-day earn-back window must NOT be counted.

    This direction was untested, which is why the frozen-``NOW`` bomb above was
    invisible: with every event seeded at one timestamp, a suite that counted the
    window correctly and one that ignored the window entirely produced the same
    number, right up until the calendar moved the fixture outside the window and
    the count went to zero. Seeding BOTH sides is what makes the window itself the
    thing under test.
    """
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    await _seed_autonomy(db, current=2, earned=4)
    await _seed_events(db, "direct_session", successes=3, corrections=1, age_days=1, tag="in")
    await _seed_events(db, "direct_session", successes=5, corrections=2, age_days=60, tag="out")

    result = await _run(db)
    (entry,) = result["earnback"]["demoted_categories"]
    assert entry["window_successes"] == 3, "events outside the window were counted"
    assert entry["window_corrections"] == 1, "events outside the window were counted"

    # The 1d/60d fixture only discriminates a LARGE window change, so pin the
    # width too — nothing else in the suite asserts it, and _EARNBACK_WINDOW_DAYS
    # is documented as mirroring autonomy.yaml `earnback.window_days`. This locks
    # the CONSTANT (drift becomes a red), not the mirror itself; the true 44d/46d
    # boundary is pinned in test_state_machine.py, where a clock CAN be injected
    # and a tight-margin fixture is therefore safe.
    assert entry["window_days"] == 45


@pytest.mark.asyncio
async def test_earnback_no_evidence_reads_zero_counts(db):
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    await _seed_autonomy(db, current=1, earned=3)
    result = await _run(db)
    (entry,) = result["earnback"]["demoted_categories"]
    assert entry["window_successes"] == 0
    assert entry["window_corrections"] == 0
    assert entry["evidence_supports_earned"] is False


@pytest.mark.asyncio
async def test_earnback_failure_degrades_to_unavailable(db):
    await cc_crud.replace_cells(db, [_cell()], now=NOW)
    await db.execute("DROP TABLE autonomy_state")
    await db.commit()
    result = await _run(db)
    assert result["earnback"]["demoted_categories"] == []
    assert result["earnback"]["unavailable"] is True
