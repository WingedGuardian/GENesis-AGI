"""Tests for cc_rate_limit_parks CRUD — the durable rate-limit park lineage.

Covers idempotent upsert (partial-unique open dedup), due-selection, claim race,
in-place re-limit + needs_user escalation, stale-resuming recovery, terminal
prune, and the dedup-slot release on escalation.
"""

from __future__ import annotations

import uuid

import pytest

from genesis.db.crud import cc_rate_limit_parks as parks


def _payload(prompt: str = "hi") -> dict:
    return {"prompt": prompt, "profile": "research"}


async def test_upsert_inserts_then_bumps_same_dedup_key(db):
    pid = await parks.upsert_open_park(
        db,
        kind="conversation",
        dedup_key="k1",
        payload=_payload(),
        origin_session_id="sess1",
        limit_kind="session",
        raw_signal="resets 5pm",
        reset_at="2026-07-22T17:00:00+00:00",
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    # Same open dedup_key → same row, attempts bumped, reset refreshed.
    pid2 = await parks.upsert_open_park(
        db,
        kind="conversation",
        dedup_key="k1",
        payload=_payload(),
        origin_session_id="sess1",
        limit_kind="session",
        raw_signal="resets 6pm",
        reset_at="2026-07-22T18:00:00+00:00",
        next_attempt_at="2026-07-22T18:00:00+00:00",
    )
    assert pid == pid2
    row = await parks.get_by_id(db, pid)
    assert row["attempts"] == 1
    assert row["reset_at"] == "2026-07-22T18:00:00+00:00"
    assert await parks.count_open(db) == 1


async def test_distinct_dedup_keys_coexist(db):
    await parks.upsert_open_park(
        db,
        kind="conversation",
        dedup_key="a",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="unknown",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    await parks.upsert_open_park(
        db,
        kind="direct_session",
        dedup_key="b",
        payload=_payload("x"),
        origin_session_id="s2",
        limit_kind="weekly",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    assert await parks.count_open(db) == 2


async def test_list_due_respects_next_attempt_at(db):
    await parks.upsert_open_park(
        db,
        kind="conversation",
        dedup_key="k",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at="2026-07-22T18:00:00+00:00",
        next_attempt_at="2026-07-22T18:00:00+00:00",
    )
    assert len(await parks.list_due(db, now="2026-07-22T17:30:00+00:00")) == 0
    assert len(await parks.list_due(db, now="2026-07-22T19:00:00+00:00")) == 1


async def test_claim_is_single_winner(db):
    pid = await parks.upsert_open_park(
        db,
        kind="conversation",
        dedup_key="k",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    assert await parks.claim(db, pid) is True
    assert await parks.claim(db, pid) is False  # already resuming
    assert (await parks.get_by_id(db, pid))["status"] == "resuming"


async def test_mark_resumed_only_from_resuming(db):
    pid = await parks.upsert_open_park(
        db,
        kind="conversation",
        dedup_key="k",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    assert await parks.mark_resumed(db, pid) is False  # still parked
    await parks.claim(db, pid)
    assert await parks.mark_resumed(db, pid) is True
    assert (await parks.get_by_id(db, pid))["status"] == "resumed"


async def test_relimit_increments_in_place_then_escalates(db):
    pid = await parks.upsert_open_park(
        db,
        kind="direct_session",
        dedup_key="k",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    await parks.claim(db, pid)
    # First re-limit: back to parked, attempts=1.
    st = await parks.relimit(
        db,
        pid,
        reset_at="2026-07-22T20:00:00+00:00",
        next_attempt_at="2026-07-22T20:00:00+00:00",
        needs_user_at_attempts=3,
    )
    assert st == "parked"
    assert (await parks.get_by_id(db, pid))["attempts"] == 1
    # Drive to the escalation threshold.
    await parks.claim(db, pid)
    await parks.relimit(db, pid, reset_at=None, next_attempt_at="x", needs_user_at_attempts=3)
    await parks.claim(db, pid)
    st_final = await parks.relimit(
        db, pid, reset_at=None, next_attempt_at="x", needs_user_at_attempts=3
    )
    assert st_final == "needs_user"
    assert (await parks.get_by_id(db, pid))["status"] == "needs_user"
    # needs_user is not due and not pruned.
    assert len(await parks.list_due(db, now="2099-01-01T00:00:00+00:00")) == 0


async def test_escalation_frees_dedup_slot(db):
    """A park escalated to needs_user releases its dedup_key so a fresh identical
    request can re-park (needs_user is not an OPEN state)."""
    pid = await parks.upsert_open_park(
        db,
        kind="conversation",
        dedup_key="same",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    await parks.claim(db, pid)
    await parks.relimit(db, pid, reset_at=None, next_attempt_at="x", needs_user_at_attempts=1)
    assert (await parks.get_by_id(db, pid))["status"] == "needs_user"
    pid_new = await parks.upsert_open_park(
        db,
        kind="conversation",
        dedup_key="same",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    assert pid_new != pid
    assert await parks.count_open(db) == 1  # only the new one


async def test_recover_stale_resuming(db):
    pid = await parks.upsert_open_park(
        db,
        kind="conversation",
        dedup_key="k",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    await parks.claim(db, pid)
    # max_age_s=0 → any claimed_at is stale → reclaimed.
    assert await parks.recover_stale_resuming(db, max_age_s=0) >= 1
    assert (await parks.get_by_id(db, pid))["status"] == "parked"


async def test_prune_terminal_keeps_needs_user(db):
    # A resumed park older than the window is pruned; needs_user is never pruned.
    pid = await parks.upsert_open_park(
        db,
        kind="conversation",
        dedup_key="k",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    await parks.claim(db, pid)
    await parks.mark_resumed(db, pid)
    # Force updated_at into the deep past so the prune window catches it.
    await db.execute(
        "UPDATE cc_rate_limit_parks SET updated_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
        (pid,),
    )
    await db.commit()
    assert await parks.prune_terminal(db, older_than_days=45) == 1
    assert await parks.get_by_id(db, pid) is None


async def test_mark_terminal_if_unchanged_versions_on_status_and_claim(db):
    """Conditional terminal cancel: fires ONLY when both the read status AND
    claimed_at still match — the TOCTOU guard for the over-bound campaign cancel.
    A plain status mismatch must no-op (return False, row untouched)."""
    pid = await parks.upsert_open_park(
        db,
        kind="direct_session",
        dedup_key="k",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    # Fresh parked row: status='parked', claimed_at IS NULL.
    uat = (await parks.get_by_id(db, pid))["updated_at"]
    # (1) status mismatch → no-op.
    assert (
        await parks.mark_terminal_if_unchanged(
            db,
            pid,
            "cancelled",
            expected_status="resuming",
            expected_claimed_at=None,
            expected_updated_at=uat,
        )
        is False
    )
    assert (await parks.get_by_id(db, pid))["status"] == "parked"
    # (2) exact match (parked, NULL, updated_at) → cancels and nulls claimed_at.
    assert (
        await parks.mark_terminal_if_unchanged(
            db,
            pid,
            "cancelled",
            expected_status="parked",
            expected_claimed_at=None,
            expected_updated_at=uat,
        )
        is True
    )
    row = await parks.get_by_id(db, pid)
    assert row["status"] == "cancelled"
    assert row["claimed_at"] is None


async def test_mark_terminal_if_unchanged_detects_refreshed_claim(db):
    """Red-team case: status can return to 'resuming' after a recover→claim
    re-entry while claimed_at is FRESH. Versioning on claimed_at (not status
    alone) makes a stale-claim cancel no-op against a live re-claim."""
    pid = await parks.upsert_open_park(
        db,
        kind="direct_session",
        dedup_key="k",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    await parks.claim(db, pid)  # parked→resuming, claimed_at=fresh
    row = await parks.get_by_id(db, pid)
    fresh_claim = row["claimed_at"]
    uat = row["updated_at"]
    assert row["status"] == "resuming" and fresh_claim is not None
    # A cancel that read a STALE claim for the same 'resuming' status must NOT
    # fire — claimed_at differs even though status matches.
    assert (
        await parks.mark_terminal_if_unchanged(
            db,
            pid,
            "cancelled",
            expected_status="resuming",
            expected_claimed_at="2026-08-01T01:00:00+00:00",
            expected_updated_at=uat,
        )
        is False
    )
    assert (await parks.get_by_id(db, pid))["status"] == "resuming"
    # The correct (status, claimed_at, updated_at) triple DOES fire.
    assert (
        await parks.mark_terminal_if_unchanged(
            db,
            pid,
            "cancelled",
            expected_status="resuming",
            expected_claimed_at=fresh_claim,
            expected_updated_at=uat,
        )
        is True
    )
    assert (await parks.get_by_id(db, pid))["status"] == "cancelled"


async def test_mark_terminal_if_unchanged_detects_aba_relimit(db):
    """Codex P2: a concurrent claim→relimit can return the row to the SAME
    (parked, NULL) the caller read while REFRESHING attempts/schedule. Versioning
    on updated_at (not just status+claimed_at) makes the stale-snapshot cancel
    no-op against that freshly re-limited work."""
    pid = await parks.upsert_open_park(
        db,
        kind="direct_session",
        dedup_key="k",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    old = await parks.get_by_id(db, pid)  # (parked, NULL, updated_at=U1)
    assert old["status"] == "parked" and old["claimed_at"] is None
    # Concurrent resume re-limits it: claim → relimit returns to (parked, NULL)
    # with a NEW updated_at and refreshed attempts.
    await parks.claim(db, pid)
    st = await parks.relimit(
        db,
        pid,
        reset_at=None,
        next_attempt_at="2026-07-22T20:00:00+00:00",
        needs_user_at_attempts=3,
    )
    assert st == "parked"
    now_row = await parks.get_by_id(db, pid)
    assert now_row["claimed_at"] is None and now_row["attempts"] == 1
    assert now_row["updated_at"] != old["updated_at"]
    # A cancel versioned on the STALE (U1) snapshot must NOT fire.
    assert (
        await parks.mark_terminal_if_unchanged(
            db,
            pid,
            "cancelled",
            expected_status="parked",
            expected_claimed_at=None,
            expected_updated_at=old["updated_at"],
        )
        is False
    )
    assert (await parks.get_by_id(db, pid))["status"] == "parked"


@pytest.mark.parametrize("bad_status", ["bogus", "PARKED", ""])
async def test_status_check_constraint(db, bad_status):
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            """INSERT INTO cc_rate_limit_parks
                   (id, kind, dedup_key, payload_json, status, attempts,
                    created_at, updated_at)
               VALUES ('x', 'conversation', 'k', '{}', ?, 0, 'n', 'n')""",
            (bad_status,),
        )
        await db.commit()


# ── A live retry is never reclaimed, however old its claim ───────────────────


async def _resuming_park(db) -> str:
    pid = await parks.upsert_open_park(
        db,
        kind="direct_session",
        dedup_key=f"k-{uuid.uuid4().hex}",
        payload=_payload(),
        origin_session_id="s",
        limit_kind="session",
        raw_signal=None,
        reset_at=None,
        next_attempt_at="2026-07-22T17:00:00+00:00",
    )
    await parks.claim(db, pid)
    return pid


async def _retry_for(db, pid: str, *, queue_status: str, session_status: str | None) -> None:
    """The queue row _redispatch would enqueue for *pid*, in a given state."""
    from genesis.cc.rate_limit_park import _RESUME_PREFIX
    from genesis.db.crud import cc_sessions
    from genesis.db.crud import direct_session_queue as dsq

    qid = await dsq.enqueue(db, prompt="p", caller_context=f"{_RESUME_PREFIX}{pid}")
    if queue_status == "claimed":
        await db.execute("UPDATE direct_session_queue SET status='claimed' WHERE id=?", (qid,))
    elif queue_status == "dispatched":
        sid = f"sess-{uuid.uuid4().hex[:8]}"
        now = "2026-12-07T10:00:00+00:00"
        await cc_sessions.create(
            db,
            id=sid,
            session_type="background_task",
            model="sonnet",
            started_at=now,
            last_activity_at=now,
            status=session_status or "active",
            source_tag="direct_session",
        )
        await dsq.mark_dispatched(db, qid, sid)
    await db.commit()


@pytest.mark.parametrize(
    ("queue_status", "session_status"),
    [("pending", None), ("claimed", None), ("dispatched", "active")],
)
async def test_a_live_retry_keeps_its_park_resuming(db, queue_status, session_status):
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status=queue_status, session_status=session_status)
    assert await parks.has_live_retry(db, pid) is True
    # max_age_s=0: the claim is "stale" by age, yet the retry is still live.
    await parks.recover_stale_resuming(db, max_age_s=0)
    assert (await parks.get_by_id(db, pid))["status"] == "resuming"


@pytest.mark.parametrize(
    ("session_status", "settled"),
    [("failed", "parked"), ("completed", "parked"), ("expired", "needs_user")],
)
async def test_a_finished_or_lost_retry_lets_the_park_be_reclaimed(db, session_status, settled):
    """A retry that failed outright is tried again; one a restart cut off
    part-way (swept 'expired') may have acted, so its park stops for the owner."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status=session_status)
    assert await parks.has_live_retry(db, pid) is False
    await parks.recover_stale_resuming(db, max_age_s=0)
    assert (await parks.get_by_id(db, pid))["status"] == settled


async def test_a_retry_of_another_park_does_not_hold_this_one(db):
    mine, other = await _resuming_park(db), await _resuming_park(db)
    await _retry_for(db, other, queue_status="pending", session_status=None)
    assert await parks.has_live_retry(db, mine) is False
    await parks.recover_stale_resuming(db, max_age_s=0)
    assert (await parks.get_by_id(db, mine))["status"] == "parked"
    assert (await parks.get_by_id(db, other))["status"] == "resuming"


async def _age(db, *, dispatched_s_ago: int | None = None, completed_s_ago: int | None = None):
    from datetime import UTC, datetime, timedelta

    def ago(n):
        return (datetime.now(UTC) - timedelta(seconds=n)).isoformat()

    if dispatched_s_ago is not None:
        await db.execute(
            "UPDATE direct_session_queue SET dispatched_at=?", (ago(dispatched_s_ago),)
        )
    if completed_s_ago is not None:
        await db.execute("UPDATE cc_sessions SET completed_at=?", (ago(completed_s_ago),))
    await db.commit()


async def test_an_active_row_past_its_timeout_is_a_lost_run(db):
    """A run the invoker would have ended at its timeout (1 h default payload
    here) but whose row a crash left 'active' does not hold the park."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="active")
    await _age(db, dispatched_s_ago=3600 + 1800 + 60)
    assert await parks.has_live_retry(db, pid) is False
    await parks.recover_stale_resuming(db, max_age_s=0)
    assert (await parks.get_by_id(db, pid))["status"] == "needs_user"


async def test_an_active_row_within_its_timeout_still_holds(db):
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="active")
    await _age(db, dispatched_s_ago=3600 + 1800 - 120)
    assert await parks.has_live_retry(db, pid) is True


async def test_a_just_completed_retry_holds_while_it_delivers(db):
    """The park is closed only after delivery; a reclaim in that gap would run
    finished work twice."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="completed")
    await _age(db, completed_s_ago=60)
    assert await parks.has_live_retry(db, pid) is True
    await parks.recover_stale_resuming(db, max_age_s=0)
    assert (await parks.get_by_id(db, pid))["status"] == "resuming"
    await _age(db, completed_s_ago=1800 + 60)
    assert await parks.has_live_retry(db, pid) is False


async def test_a_malformed_queue_row_breaks_nothing(db):
    pid = await _resuming_park(db)
    await db.execute(
        "INSERT INTO direct_session_queue (id, payload_json, status, created_at) "
        "VALUES ('dsq-bad', '{not json', 'pending', '2026-12-07T00:00:00+00:00')"
    )
    await db.commit()
    assert await parks.has_live_retry(db, pid) is False
    await parks.recover_stale_resuming(db, max_age_s=0)
    assert (await parks.get_by_id(db, pid))["status"] == "parked"


def test_the_live_retry_check_uses_the_resume_prefix():
    from genesis.cc.rate_limit_park import _RESUME_PREFIX

    assert f"'{_RESUME_PREFIX}' ||" in parks._RETRY_ROW


async def _dispatched_session_id(db) -> str:
    row = await (
        await db.execute("SELECT session_id FROM direct_session_queue WHERE status='dispatched'")
    ).fetchone()
    return row[0]


async def test_in_process_a_retry_in_the_runner_holds_however_long_it_waited(db):
    """With the runner's ids, a dispatched retry is live while the runner holds
    it, even long past its timeout (it may have waited for a slot)."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="active")
    await _age(db, dispatched_s_ago=10 * 3600)
    sid = await _dispatched_session_id(db)
    assert await parks.has_live_retry(db, pid, live_session_ids={sid}) is True
    await parks.recover_stale_resuming(db, max_age_s=0, live_session_ids={sid})
    assert (await parks.get_by_id(db, pid))["status"] == "resuming"


async def test_in_process_a_retry_the_runner_does_not_hold_is_lost(db):
    """After a restart the runner holds nothing: a just-dispatched row left
    'active' by the crash is settled at once, not held for the idle sweep. It
    started, so it may have acted: its park stops for the owner."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="active")
    assert await parks.has_live_retry(db, pid, live_session_ids=set()) is False
    await parks.recover_stale_resuming(db, max_age_s=0, live_session_ids=set())
    assert (await parks.get_by_id(db, pid))["status"] == "needs_user"


async def test_in_process_a_queued_retry_still_holds(db):
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="pending", session_status=None)
    assert await parks.has_live_retry(db, pid, live_session_ids=set()) is True


async def test_the_runner_ids_may_be_passed_as_a_callable(db):
    """Read at query time; a callable that raises falls back to the time-bounded check."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="active")
    sid = (await (await db.execute("SELECT session_id FROM direct_session_queue")).fetchone())[0]
    assert await parks.has_live_retry(db, pid, lambda: frozenset({sid})) is True
    assert await parks.has_live_retry(db, pid, lambda: frozenset()) is False

    def broken():
        raise RuntimeError("runner gone")

    assert await parks.has_live_retry(db, pid, broken) is True  # active, within its timeout
    await parks.recover_stale_resuming(db, max_age_s=0, live_session_ids=lambda: frozenset({sid}))
    assert (await parks.get_by_id(db, pid))["status"] == "resuming"
    await parks.recover_stale_resuming(db, max_age_s=0, live_session_ids=lambda: frozenset())
    assert (await parks.get_by_id(db, pid))["status"] == "needs_user"


@pytest.mark.parametrize("fn", ["has_live_retry", "recover_stale_resuming"])
def test_the_ids_are_read_with_no_await_before_the_query(fn):
    """The exactness rests on no event-loop yield between reading the runner's
    ids (_live_retry) and submitting the one statement."""
    import inspect

    src = inspect.getsource(getattr(parks, fn))
    body = src.split("_live_retry(", 1)[1].split("await db.execute", 1)[0]
    assert "await" not in body


async def test_a_park_whose_retry_completed_is_closed_not_reclaimed(db):
    """Its close after delivery was lost: reclaiming it would send the work again."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="completed")
    await _age(db, completed_s_ago=1800 + 60)  # past the fallback delivery window
    assert await parks.close_delivered_resuming(db) == 1
    assert (await parks.get_by_id(db, pid))["status"] == "resumed"
    await parks.recover_stale_resuming(db, max_age_s=0, live_session_ids=lambda: frozenset())
    assert (await parks.get_by_id(db, pid))["status"] == "resumed"


@pytest.mark.parametrize("session_status", ["active", "failed", "expired"])
async def test_a_park_whose_retry_did_not_complete_stays_open(db, session_status):
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status=session_status)
    assert await parks.close_delivered_resuming(db) == 0
    assert (await parks.get_by_id(db, pid))["status"] == "resuming"


async def test_reclaim_skips_a_completed_retry_the_close_missed(db):
    """The retry completed after the close ran and left the live set before the
    reclaim read it: the reclaim itself must still see the completion."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="completed")
    await parks.recover_stale_resuming(db, max_age_s=0, live_session_ids=lambda: frozenset())
    assert (await parks.get_by_id(db, pid))["status"] == "resuming"


async def _set_error(db, error: str) -> None:
    import json as _json

    await db.execute("UPDATE cc_sessions SET metadata=?", (_json.dumps({"error": error}),))
    await db.commit()


@pytest.mark.parametrize(
    ("error", "settled"),
    [
        ("CancelledError: session cancelled", "needs_user"),
        ("CCProcessError: monthly spend limit reached", "parked"),
    ],
)
async def test_a_cancelled_retry_stops_and_a_failed_one_is_retried(db, error, settled):
    """A graceful stop records the cancel error: that run was cut off part-way.
    A run that failed for any other reason is tried again, as before."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="failed")
    await _set_error(db, error)
    await parks.recover_stale_resuming(db, max_age_s=0, live_session_ids=lambda: frozenset())
    assert (await parks.get_by_id(db, pid))["status"] == settled
    assert await parks.was_cut_off(db, pid) is (settled == "needs_user")


async def test_a_park_whose_retry_never_started_is_retried(db):
    """No retry session (the claim died before dispatch): nothing ran, so it
    is safe to run."""
    pid = await _resuming_park(db)
    await parks.recover_stale_resuming(db, max_age_s=0, live_session_ids=lambda: frozenset())
    assert (await parks.get_by_id(db, pid))["status"] == "parked"
    assert await parks.was_cut_off(db, pid) is False


async def test_a_cut_off_retry_of_another_park_does_not_stop_this_one(db):
    mine, other = await _resuming_park(db), await _resuming_park(db)
    await _retry_for(db, other, queue_status="dispatched", session_status="expired")
    await parks.recover_stale_resuming(db, max_age_s=0)
    assert (await parks.get_by_id(db, mine))["status"] == "parked"
    assert (await parks.get_by_id(db, other))["status"] == "needs_user"


async def test_only_the_newest_retry_decides(db):
    """An older retry cut off in an earlier cycle does not stop the park when
    its newest retry failed for another reason."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="expired")
    await db.execute("UPDATE direct_session_queue SET created_at='2026-12-01T00:00:00+00:00'")
    await _retry_for(db, pid, queue_status="dispatched", session_status="failed")
    await parks.recover_stale_resuming(db, max_age_s=0, live_session_ids=lambda: frozenset())
    assert (await parks.get_by_id(db, pid))["status"] == "parked"
    assert await parks.was_cut_off(db, pid) is False


async def test_the_live_set_is_read_once_so_a_leaving_retry_is_not_re_parked(db):
    """A retry still in the runner's set when the settle runs stays resuming;
    a second read in the same settle (which could miss it) never happens."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="failed")
    await _set_error(db, "CancelledError: session cancelled")
    sid = await _dispatched_session_id(db)
    reads = []

    def _live():
        reads.append(1)
        return frozenset({sid}) if len(reads) == 1 else frozenset()

    await parks.recover_stale_resuming(db, max_age_s=0, live_session_ids=_live)
    assert len(reads) == 1
    assert (await parks.get_by_id(db, pid))["status"] == "resuming"
    await parks.recover_stale_resuming(db, max_age_s=0, live_session_ids=_live)
    assert (await parks.get_by_id(db, pid))["status"] == "needs_user"


async def test_a_cut_off_park_closes_once_alerted_and_lists_apart(db):
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="expired")
    await parks.recover_stale_resuming(db, max_age_s=0)
    assert [p["id"] for p in await parks.list_cut_off_needs_user(db)] == [pid]
    assert await parks.close_alerted_cut_off(db, pid) is True
    assert (await parks.get_by_id(db, pid))["status"] == "cancelled"
    assert await parks.list_cut_off_needs_user(db) == []
    assert await parks.close_alerted_cut_off(db, pid) is False


async def test_a_live_retry_s_park_is_not_listed_or_closed_as_cut_off(db):
    """relimit sets needs_user from inside a retry that ran out of attempts,
    before its session is marked failed: that park is not cut off."""
    pid = await _resuming_park(db)
    await _retry_for(db, pid, queue_status="dispatched", session_status="active")
    await db.execute("UPDATE cc_rate_limit_parks SET status='needs_user' WHERE id=?", (pid,))
    await db.commit()
    sid = await _dispatched_session_id(db)
    assert await parks.list_cut_off_needs_user(db, live_session_ids=lambda: frozenset({sid})) == []
    assert await parks.close_alerted_cut_off(db, pid, live_session_ids=lambda: frozenset({sid})) is False
    # The retry then ends as a re-limit, not a cut-off: still not closable.
    await _set_error(db, "rate_limited: parked for resume")
    await db.execute("UPDATE cc_sessions SET status='failed'")
    await db.commit()
    assert await parks.close_alerted_cut_off(db, pid, live_session_ids=lambda: frozenset()) is False
    assert (await parks.get_by_id(db, pid))["status"] == "needs_user"

