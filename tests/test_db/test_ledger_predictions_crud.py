"""CRUD gate tests for ``ledger_predictions`` (WS-2 P1a, falsifiability gate 1).

The writer must make unmeasurable predictions unwritable: every rejection in
the matrix below is a ``ValueError`` raised BEFORE any SQL executes. All
clocks are injected — no wall-clock dependence.
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from genesis.db.crud import ledger_predictions as lp

NOW = datetime(2026, 7, 16, 12, 0, 0, tzinfo=UTC)
DEADLINE = (NOW + timedelta(hours=24)).isoformat()


async def _mk(db, **overrides) -> dict:
    kwargs = dict(
        action_class="outreach_send",
        subject_ref_type="outreach",
        subject_ref_id="o-1",
        domain="outreach.reminder",
        metric="reply_received",
        confidence=0.5,
        deadline_at=DEADLINE,
        provenance="policy_prior",
        predictor="test",
        now=NOW,
    )
    kwargs.update(overrides)
    return await lp.create(db, **kwargs)


# ── round-trip ───────────────────────────────────────────────────────────────


async def test_create_round_trip(db):
    row = await _mk(db, rationale="because", metadata={"seed": "base_rate"})
    assert row["status"] == "open"
    assert row["comparator"] == "is_true"
    assert row["confidence"] == 0.5
    assert row["metric"] == "reply_received"
    # canonical UTC-offset ISO on both stamped timestamps
    assert row["created_at"].endswith("+00:00")
    assert row["deadline_at"].endswith("+00:00")
    assert row["brier"] is None
    fetched = await lp.get_by_id(db, row["id"])
    assert fetched == row


async def test_get_by_id_missing(db):
    assert await lp.get_by_id(db, "nope") is None


# ── the rejection matrix (gate 1) ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"metric": "vibes_good"}, "unknown metric"),
        # metric/action_class cross-wiring
        ({"action_class": "task_execution"}, "belongs to action_class"),
        # comparator outside the metric's domain
        ({"comparator": "le", "threshold": 5.0}, "not allowed for metric"),
        # threshold pairing, both directions
        ({"threshold": 5.0}, "threshold is required.*forbidden"),
        (
            {
                "metric": "runtime_ms_le",
                "action_class": "scheduled_job",
                "comparator": "le",
                "threshold": None,
            },
            "threshold is required",
        ),
        # confidence bounds
        ({"confidence": 0.0}, "confidence"),
        ({"confidence": 0.005}, "confidence"),
        ({"confidence": 0.995}, "confidence"),
        ({"confidence": 1.0}, "confidence"),
        # deadline horizon: past, exactly-now, beyond cap, garbage
        ({"deadline_at": (NOW - timedelta(hours=1)).isoformat()}, "deadline_at"),
        ({"deadline_at": NOW.isoformat()}, "deadline_at"),
        ({"deadline_at": (NOW + timedelta(days=31)).isoformat()}, "deadline_at"),
        ({"deadline_at": "not-a-date"}, "full ISO timestamp"),
        # bare date is valid for bitemporal valid_at fields, NOT for a deadline
        ({"deadline_at": "2026-07-20"}, "full ISO timestamp"),
        ({"provenance": "vibes"}, "provenance"),
    ],
)
async def test_writer_rejection_matrix(db, overrides, match):
    with pytest.raises(ValueError, match=match):
        await _mk(db, **overrides)
    # nothing was written
    assert await lp.list_by_subject(db, action_class="outreach_send", subject_ref_id="o-1") == []


async def test_dedupe_unique_key_raises(db):
    """Same (action_class, subject, metric) twice → IntegrityError for the
    caller to decide (P1b hooks debug-log legitimate re-entries)."""
    await _mk(db)
    with pytest.raises(sqlite3.IntegrityError):
        await _mk(db)
    # different metric on the same subject is a distinct prediction
    await _mk(db, metric="positive_engagement")


# ── grade-side helpers ───────────────────────────────────────────────────────


async def test_list_due_open_filters_and_orders(db):
    late = await _mk(
        db, subject_ref_id="o-late", deadline_at=(NOW + timedelta(hours=2)).isoformat()
    )
    early = await _mk(
        db, subject_ref_id="o-early", deadline_at=(NOW + timedelta(hours=1)).isoformat()
    )
    await _mk(db, subject_ref_id="o-notdue", deadline_at=(NOW + timedelta(hours=20)).isoformat())

    due = await lp.list_due_open(db, now=NOW + timedelta(hours=3))
    assert [r["id"] for r in due] == [early["id"], late["id"]]

    # resolved rows leave the queue
    assert await lp.resolve(
        db, early["id"], status="resolved", outcome_value=0, resolver="mechanical_absence"
    )
    due = await lp.list_due_open(db, now=NOW + timedelta(hours=3))
    assert [r["id"] for r in due] == [late["id"]]


async def test_list_by_subject(db):
    await _mk(db)
    await _mk(db, metric="positive_engagement")
    rows = await lp.list_by_subject(db, action_class="outreach_send", subject_ref_id="o-1")
    assert [r["metric"] for r in rows] == ["positive_engagement", "reply_received"]


async def test_resolve_sets_outcome_brier_and_is_idempotent(db):
    row = await _mk(db, confidence=0.8)
    ok = await lp.resolve(
        db,
        row["id"],
        status="resolved",
        outcome_value=1,
        resolver="mechanical",
        evidence_ref="outreach_history:o-1",
        now=NOW + timedelta(hours=25),
    )
    assert ok
    graded = await lp.get_by_id(db, row["id"])
    assert graded["status"] == "resolved"
    assert graded["outcome_value"] == 1
    assert graded["resolver"] == "mechanical"
    assert graded["evidence_ref"] == "outreach_history:o-1"
    assert graded["resolved_at"].endswith("+00:00")
    assert graded["brier"] == pytest.approx((0.8 - 1) ** 2)
    # double-grading is a no-op (guarded WHERE)
    assert not await lp.resolve(
        db, row["id"], status="resolved", outcome_value=0, resolver="mechanical"
    )
    assert (await lp.get_by_id(db, row["id"]))["outcome_value"] == 1


async def test_resolve_via_fuzzy_queue(db):
    """open → fuzzy_pending (queue) → fuzzy_resolved (the M8-bounded lane)."""
    row = await _mk(db)
    assert await lp.resolve(db, row["id"], status="fuzzy_pending")
    mid = await lp.get_by_id(db, row["id"])
    assert mid["status"] == "fuzzy_pending"
    assert mid["outcome_value"] is None
    assert await lp.resolve(
        db, row["id"], status="fuzzy_resolved", outcome_value=0, resolver="llm_fallback"
    )
    assert (await lp.get_by_id(db, row["id"]))["status"] == "fuzzy_resolved"


async def test_resolve_status_outcome_pairing(db):
    """Codex P2 (#1104): a scored status without a grade would silently drop
    the row from the grader's queue ungraded; non-scored statuses must never
    carry a grade."""
    row = await _mk(db)
    with pytest.raises(ValueError, match="requires an outcome_value"):
        await lp.resolve(db, row["id"], status="resolved")
    with pytest.raises(ValueError, match="requires an outcome_value"):
        await lp.resolve(db, row["id"], status="fuzzy_resolved", resolver="llm_fallback")
    with pytest.raises(ValueError, match="must not carry an outcome_value"):
        await lp.resolve(db, row["id"], status="void", outcome_value=0, resolver="mechanical")
    with pytest.raises(ValueError, match="must not carry an outcome_value"):
        await lp.resolve(
            db, row["id"], status="unresolvable", outcome_value=1, resolver="mechanical"
        )
    # non-scored terminal states without a grade are the legitimate form
    assert await lp.resolve(db, row["id"], status="void")
    assert (await lp.get_by_id(db, row["id"]))["status"] == "void"


async def test_resolve_validation(db):
    row = await _mk(db)
    with pytest.raises(ValueError, match="invalid target status"):
        await lp.resolve(db, row["id"], status="open")
    with pytest.raises(ValueError, match="resolver is required"):
        await lp.resolve(db, row["id"], status="resolved", outcome_value=1)
    with pytest.raises(ValueError, match="invalid resolver"):
        await lp.resolve(db, row["id"], status="resolved", outcome_value=1, resolver="oracle")
    with pytest.raises(ValueError, match="outcome_value"):
        await lp.resolve(db, row["id"], status="resolved", outcome_value=2, resolver="mechanical")
    # row untouched by all rejected calls
    assert (await lp.get_by_id(db, row["id"]))["status"] == "open"


# ── stated_share_window (WS-2 P3 secondary falsifier) ──────────────────────


async def test_stated_share_window_empty_is_zero_not_null(db):
    """SUM over an empty window is NULL in SQLite; the helper must return 0."""
    window = await lp.stated_share_window(db, now=NOW)
    assert window == {
        "total": 0,
        "stated": 0,
        "oldest": None,
        "mature": False,
        "window_days": 28,
        "cohort_fingerprint": hashlib.sha256(b"").hexdigest(),
    }


async def test_stated_share_window_empty_window_on_mature_ledger(db):
    """An aged-out window on an old ledger: 0/0 counts, still mature.

    The window rows are gone but the earliest row predates the cutoff, so the
    single-statement snapshot must still report ``oldest`` (carried by the
    LEFT JOIN sentinel row) and ``mature`` — losing either would read a
    collected ledger as a young one.
    """
    old = NOW - timedelta(days=30)
    old_row = await _mk(
        db,
        subject_ref_id="old",
        provenance="stated",
        now=old,
        deadline_at=(old + timedelta(hours=12)).isoformat(),
    )
    window = await lp.stated_share_window(db, now=NOW)
    assert window["total"] == 0
    assert window["stated"] == 0
    assert window["oldest"] == old_row["created_at"]
    assert window["mature"] is True
    assert window["cohort_fingerprint"] == hashlib.sha256(b"").hexdigest()


async def test_stated_share_window_counts_only_the_window(db):
    old = NOW - timedelta(days=30)
    await _mk(
        db,
        subject_ref_id="old",
        provenance="stated",
        now=old,
        deadline_at=(old + timedelta(hours=12)).isoformat(),
    )
    await _mk(db, subject_ref_id="recent-stated", provenance="stated", now=NOW - timedelta(days=1))
    await _mk(db, subject_ref_id="recent-prior", provenance="policy_prior", now=NOW)
    window = await lp.stated_share_window(db, now=NOW)
    assert window["total"] == 2
    assert window["stated"] == 1
    assert window["mature"] is True  # the oldest row predates the window


async def test_stated_share_window_immature_when_ledger_is_young(db):
    await _mk(db, provenance="stated", now=NOW - timedelta(days=3))
    window = await lp.stated_share_window(db, now=NOW)
    assert window["total"] == 1
    assert window["stated"] == 1
    assert window["mature"] is False


async def test_stated_share_cohort_fingerprint_tracks_the_window_rows(db):
    """Same cohort re-read is stable; a changed cohort changes the fingerprint.

    Counts alone cannot tell a later disjoint window with the same
    ``(total, stated)`` from the original one — the fingerprint must. A row
    OUTSIDE the window (the maturity anchor) must not move it.
    """
    old_now = NOW - timedelta(days=30)
    await _mk(
        db,
        subject_ref_id="old",
        now=old_now,
        deadline_at=(old_now + timedelta(hours=24)).isoformat(),
    )
    await _mk(db, subject_ref_id="recent-prior", now=NOW - timedelta(days=1))
    first = await lp.stated_share_window(db, now=NOW)
    again = await lp.stated_share_window(db, now=NOW)
    assert first["cohort_fingerprint"] == again["cohort_fingerprint"]
    assert first["total"] == 1 and first["stated"] == 0

    # A new row inside the window is new evidence: fingerprint changes.
    await _mk(db, subject_ref_id="another-prior", now=NOW)
    widened = await lp.stated_share_window(db, now=NOW)
    assert widened["cohort_fingerprint"] != first["cohort_fingerprint"]

    # A disjoint window 29 days later holding one unstated row reproduces the
    # original (1, 0) counts but must NOT reproduce its fingerprint.
    later_now = NOW + timedelta(days=29)
    await _mk(
        db,
        subject_ref_id="later-prior",
        now=later_now,
        deadline_at=(later_now + timedelta(hours=24)).isoformat(),
    )
    later = await lp.stated_share_window(db, now=later_now)
    # recent-prior (NOW-1) and later-prior are both in the 28d window of
    # later_now (cutoff NOW+1)... recent-prior is 1 day before the cutoff, so
    # only later-prior counts, plus another-prior at NOW is also outside.
    assert later["total"] == 1 and later["stated"] == 0
    assert later["cohort_fingerprint"] != first["cohort_fingerprint"]
