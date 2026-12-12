"""Tests for follow_ups CRUD — retention cleanup + four-axis foundation."""

import pytest

from genesis.db.crud import follow_ups

_BASE = dict(
    source="test",
    content="test follow-up",
    reason="testing",
    strategy="ego_judgment",
    priority="medium",
)


async def test_purge_completed_deletes_old(db):
    """Old completed follow-ups are deleted."""
    fid = await follow_ups.create(db, **_BASE)
    # Mark completed with an old timestamp
    await db.execute(
        "UPDATE follow_ups SET status = 'completed', "
        "completed_at = '2025-01-01T00:00:00+00:00' WHERE id = ?",
        (fid,),
    )
    await db.commit()

    count = await follow_ups.purge_completed(db)
    assert count == 1
    row = await follow_ups.get_by_id(db, fid)
    assert row is None


async def test_purge_completed_keeps_recent(db):
    """Recently completed follow-ups survive."""
    fid = await follow_ups.create(db, **_BASE)
    await follow_ups.update_status(db, fid, status="completed", resolution_notes="done")

    count = await follow_ups.purge_completed(db)
    assert count == 0
    row = await follow_ups.get_by_id(db, fid)
    assert row is not None


async def test_purge_completed_keeps_pinned(db):
    """Pinned follow-ups are never purged regardless of age."""
    fid = await follow_ups.create(db, **_BASE)
    await db.execute(
        "UPDATE follow_ups SET status = 'completed', pinned = 1, "
        "completed_at = '2025-01-01T00:00:00+00:00' WHERE id = ?",
        (fid,),
    )
    await db.commit()

    count = await follow_ups.purge_completed(db)
    assert count == 0
    row = await follow_ups.get_by_id(db, fid)
    assert row is not None


async def _complete_long_ago(db, fid):
    await db.execute(
        "UPDATE follow_ups SET status = 'completed', "
        "completed_at = '2025-01-01T00:00:00+00:00' WHERE id = ?",
        (fid,),
    )
    await db.commit()


async def test_purge_completed_keeps_a_keyed_tabled_finding(db):
    """A tabled finding's ``component::defect`` key stops it being tabled twice
    and holds its issue link, so the 30-day purge keeps it. Machine keys (inbox
    hashes) and keyed hot rows are purged as before."""
    finding = await follow_ups.create(
        db, **_BASE, kind="tabled", dedup_key="scripts/x.py::reads-a-stale-snapshot"
    )
    hashed = await follow_ups.create(db, **_BASE, kind="tabled", dedup_key="ab" * 32)
    hot = await follow_ups.create(db, **_BASE, dedup_key="scripts/y.py::not-tabled")
    for fid in (finding, hashed, hot):
        await _complete_long_ago(db, fid)

    assert await follow_ups.purge_completed(db) == 2
    assert await follow_ups.get_by_id(db, finding) is not None
    assert await follow_ups.get_by_id(db, hashed) is None
    assert await follow_ups.get_by_id(db, hot) is None


async def test_find_by_dedup_key_returns_the_holder_in_any_status(db):
    key = "scripts/x.py::reads-a-stale-snapshot"
    assert await follow_ups.find_by_dedup_key(db, key) is None
    assert await follow_ups.find_by_dedup_key(db, "") is None
    fid = await follow_ups.create(db, **_BASE, kind="tabled", dedup_key=key)
    await follow_ups.update_status(db, fid, status="completed", resolution_notes="filed")
    await follow_ups.escalate(db, fid, "https://github.com/o/r/issues/7")
    assert await follow_ups.find_by_dedup_key(db, key) == {
        "id": fid,
        "status": "completed",
        "kind": "tabled",
        "escalated_to": "https://github.com/o/r/issues/7",
    }


async def test_purge_completed_keeps_pending(db):
    """Pending follow-ups are never touched."""
    fid = await follow_ups.create(db, **_BASE)

    count = await follow_ups.purge_completed(db)
    assert count == 0
    row = await follow_ups.get_by_id(db, fid)
    assert row is not None
    assert row["status"] == "pending"


# ── absorb_followup: repo-pulse conditional absorb (a8a4f59e) ─────────────


async def test_absorb_followup_completes_open_row(db):
    """A pending row is marked completed with PR evidence + completed_at."""
    fid = await follow_ups.create(db, **_BASE)
    changed = await follow_ups.absorb_followup(db, fid, evidence="PR #1305 [repo-pulse exact]")
    assert changed is True
    row = await follow_ups.get_by_id(db, fid)
    assert row["status"] == "completed"
    assert row["completed_at"]
    assert "PR #1305" in row["resolution_notes"]


async def test_absorb_followup_appends_not_overwrites_notes(db):
    """Prior resolution_notes context is preserved (append, never clobber)."""
    fid = await follow_ups.create(db, **_BASE)
    await follow_ups.update_notes(db, fid, resolution_notes="earlier triage note")
    await follow_ups.absorb_followup(db, fid, evidence="PR #42 evidence")
    row = await follow_ups.get_by_id(db, fid)
    assert "earlier triage note" in row["resolution_notes"]
    assert "PR #42 evidence" in row["resolution_notes"]


async def test_absorb_followup_skips_non_open_row(db):
    """Lost-update safety: a row a concurrent writer moved off open (e.g.
    'blocked') is NOT clobbered — the absorb no-ops and returns False."""
    fid = await follow_ups.create(db, **_BASE)
    await follow_ups.update_status(db, fid, status="blocked", blocked_reason="waiting")
    changed = await follow_ups.absorb_followup(db, fid, evidence="PR #99")
    assert changed is False
    row = await follow_ups.get_by_id(db, fid)
    assert row["status"] == "blocked"
    assert "PR #99" not in (row["resolution_notes"] or "")


async def test_absorb_followup_idempotent_replay(db):
    """A re-covered enumeration window absorbing the same row twice: the first
    transitions it, the second matches nothing (already completed)."""
    fid = await follow_ups.create(db, **_BASE)
    assert await follow_ups.absorb_followup(db, fid, evidence="PR #7") is True
    assert await follow_ups.absorb_followup(db, fid, evidence="PR #7 again") is False
    row = await follow_ups.get_by_id(db, fid)
    assert row["resolution_notes"].count("PR #7") == 1


async def test_absorb_followup_refuses_tabled_kind(db):
    """Atomic kind guard: the cold tabled/idea lane is never absorbed, even when
    'pending' and even if a caller's snapshot was stale (Codex P2)."""
    fid = await follow_ups.create(db, **_BASE)
    await follow_ups.set_kind(db, fid, "tabled")
    assert await follow_ups.absorb_followup(db, fid, evidence="PR #1") is False
    assert (await follow_ups.get_by_id(db, fid))["status"] == "pending"


async def test_absorb_followup_require_unpinned_refuses_pinned(db):
    """require_unpinned=True (the worker's auto-absorb) refuses a pinned row
    atomically — closing the load→UPDATE pin race. The dashboard path
    (require_unpinned=False) can still complete a pinned row (human override)."""
    fid = await follow_ups.create(db, **_BASE)
    await follow_ups.set_pinned(db, fid, True)
    assert (
        await follow_ups.absorb_followup(db, fid, evidence="PR #1", require_unpinned=True)
    ) is False
    assert (await follow_ups.get_by_id(db, fid))["status"] == "pending"
    assert await follow_ups.absorb_followup(db, fid, evidence="PR #1") is True
    assert (await follow_ups.get_by_id(db, fid))["status"] == "completed"


async def test_get_open_followups_single_snapshot(db):
    """One consistent snapshot of the hot open lane: pending + in_progress,
    kind='follow_up' only; tabled and terminal rows excluded."""
    fp = await follow_ups.create(db, **_BASE)  # pending
    fi = await follow_ups.create(db, **_BASE)
    await follow_ups.update_status(db, fi, status="in_progress")
    ft = await follow_ups.create(db, **_BASE)
    await follow_ups.set_kind(db, ft, "tabled")  # cold lane — excluded
    fc = await follow_ups.create(db, **_BASE)
    await follow_ups.update_status(db, fc, status="completed")  # terminal — excluded
    ids = {r["id"] for r in await follow_ups.get_open_followups(db)}
    assert ids == {fp, fi}


async def test_purge_failed_old(db):
    """Old failed follow-ups are also purged."""
    fid = await follow_ups.create(db, **_BASE)
    await db.execute(
        "UPDATE follow_ups SET status = 'failed', "
        "completed_at = '2025-01-01T00:00:00+00:00' WHERE id = ?",
        (fid,),
    )
    await db.commit()

    count = await follow_ups.purge_completed(db)
    assert count == 1


# ─── Four-axis foundation: kind / domain / goal_id ───────────────────────────


async def test_create_with_kind_and_domain(db):
    """create() persists kind, domain, and goal_id."""
    fid = await follow_ups.create(
        db,
        **_BASE,
        kind="tabled",
        domain="internal",
        goal_id="g1",
    )
    row = await follow_ups.get_by_id(db, fid)
    assert row["kind"] == "tabled"
    assert row["domain"] == "internal"
    assert row["goal_id"] == "g1"


async def test_create_defaults(db):
    """Defaults: kind='follow_up', domain NULL, goal_id NULL."""
    fid = await follow_ups.create(db, **_BASE)
    row = await follow_ups.get_by_id(db, fid)
    assert row["kind"] == "follow_up"
    assert row["domain"] is None
    assert row["goal_id"] is None


async def test_get_actionable_excludes_tabled(db):
    """Tabled follow-ups never appear in the actionable feed unless opted in."""
    fu = await follow_ups.create(db, **_BASE)
    tabled = await follow_ups.create(db, **_BASE, kind="tabled")

    ids = {r["id"] for r in await follow_ups.get_actionable(db)}
    assert fu in ids
    assert tabled not in ids

    ids_all = {r["id"] for r in await follow_ups.get_actionable(db, include_tabled=True)}
    assert tabled in ids_all


async def test_get_pending_excludes_tabled(db):
    """The dispatcher/pending feeds also exclude tabled by default."""
    tabled = await follow_ups.create(db, **_BASE, kind="tabled")
    ids = {r["id"] for r in await follow_ups.get_pending(db)}
    assert tabled not in ids


async def test_set_kind_moves_lane(db):
    fid = await follow_ups.create(db, **_BASE)
    assert await follow_ups.set_kind(db, fid, "tabled")
    row = await follow_ups.get_by_id(db, fid)
    assert row["kind"] == "tabled"


async def test_set_kind_rejects_invalid(db):
    fid = await follow_ups.create(db, **_BASE)
    with pytest.raises(ValueError):
        await follow_ups.set_kind(db, fid, "bogus")


async def test_set_domain_and_clear(db):
    fid = await follow_ups.create(db, **_BASE)
    assert await follow_ups.set_domain(db, fid, "user_world")
    assert (await follow_ups.get_by_id(db, fid))["domain"] == "user_world"
    assert await follow_ups.set_domain(db, fid, None)
    assert (await follow_ups.get_by_id(db, fid))["domain"] is None


async def test_delete_removes_row(db):
    fid = await follow_ups.create(db, **_BASE)
    assert await follow_ups.delete(db, fid)
    assert await follow_ups.get_by_id(db, fid) is None


async def test_query_page_filters_search_and_null_domain(db):
    await follow_ups.create(
        db,
        **{**_BASE, "content": "alpha internal item"},
        domain="internal",
    )
    await follow_ups.create(
        db,
        **{**_BASE, "content": "beta user item"},
        domain="user_world",
    )
    await follow_ups.create(db, **{**_BASE, "content": "gamma unclassified"})

    internal = await follow_ups.query_page(db, domain="internal")
    assert internal and all(r["domain"] == "internal" for r in internal)

    hits = await follow_ups.query_page(db, search="alpha")
    assert len(hits) == 1 and "alpha" in hits[0]["content"]

    nulls = await follow_ups.query_page(db, domain="__null__")
    assert nulls and all(r["domain"] is None for r in nulls)

    total = await follow_ups.count_filtered(db)
    assert total == 3


async def test_query_page_rejects_nothing_on_bad_sort(db):
    """Unknown sort falls back to priority instead of raising/injecting."""
    await follow_ups.create(db, **_BASE)
    rows = await follow_ups.query_page(db, sort="; DROP TABLE follow_ups; --")
    assert len(rows) == 1


async def test_set_priority_updates(db):
    fid = await follow_ups.create(db, **_BASE)
    assert await follow_ups.set_priority(db, fid, "critical")
    assert (await follow_ups.get_by_id(db, fid))["priority"] == "critical"


async def test_set_priority_rejects_invalid(db):
    fid = await follow_ups.create(db, **_BASE)
    with pytest.raises(ValueError):
        await follow_ups.set_priority(db, fid, "urgent")


async def test_set_priority_unknown_id_returns_false(db):
    assert await follow_ups.set_priority(db, "nope", "high") is False


async def test_delete_batch_removes_all(db):
    ids = [await follow_ups.create(db, **_BASE) for _ in range(3)]
    assert await follow_ups.delete_batch(db, ids) == 3
    for fid in ids:
        assert await follow_ups.get_by_id(db, fid) is None
    # Empty selection is a no-op, not an error.
    assert await follow_ups.delete_batch(db, []) == 0


async def test_set_kind_batch_moves_lane(db):
    ids = [await follow_ups.create(db, **_BASE) for _ in range(2)]
    assert await follow_ups.set_kind_batch(db, ids, "tabled") == 2
    for fid in ids:
        assert (await follow_ups.get_by_id(db, fid))["kind"] == "tabled"


async def test_set_kind_batch_rejects_invalid(db):
    fid = await follow_ups.create(db, **_BASE)
    with pytest.raises(ValueError):
        await follow_ups.set_kind_batch(db, [fid], "bogus")


async def test_update_status_batch_stamps_completed_at(db):
    ids = [await follow_ups.create(db, **_BASE) for _ in range(2)]
    assert (
        await follow_ups.update_status_batch(db, ids, "completed", resolution_notes="bulk done")
        == 2
    )
    for fid in ids:
        row = await follow_ups.get_by_id(db, fid)
        assert row["status"] == "completed"
        assert row["completed_at"] is not None
        assert row["resolution_notes"] == "bulk done"


# ─── completed_at re-stamp semantics (idempotent terminal re-write) ──────────
# completed_at feeds three GC/report windows (get_recently_resolved /
# purge_completed / get_recently_completed). A notes-only status update passes
# an already-terminal status back in; it must NOT reset completed_at (which
# would silently move the row in those windows / reset the reaper clock). But a
# GENUINE transition INTO a terminal state — e.g. the ego resolving a `failed`
# follow-up to `completed` (ego/dispatch.py) — MUST stamp fresh.

_OLD = "2025-01-01T00:00:00+00:00"


async def _force_terminal(db, fid, status, completed_at=_OLD):
    await db.execute(
        "UPDATE follow_ups SET status = ?, completed_at = ? WHERE id = ?",
        (status, completed_at, fid),
    )
    await db.commit()


async def test_notes_only_rewrite_preserves_completed_at(db):
    """Re-writing a completed row with the same status (notes-only) keeps completed_at."""
    fid = await follow_ups.create(db, **_BASE)
    await _force_terminal(db, fid, "completed")
    await follow_ups.update_status(db, fid, "completed", resolution_notes="later note")
    row = await follow_ups.get_by_id(db, fid)
    assert row["completed_at"] == _OLD  # preserved, NOT re-stamped
    assert row["resolution_notes"] == "later note"


async def test_failed_to_completed_stamps_fresh(db):
    """A genuine failed→completed transition (ego resolution) stamps completed_at fresh."""
    fid = await follow_ups.create(db, **_BASE)
    await _force_terminal(db, fid, "failed")
    await follow_ups.update_status(db, fid, "completed", resolution_notes="ego resolved")
    row = await follow_ups.get_by_id(db, fid)
    assert row["status"] == "completed"
    # ISO-8601 sorts lexically: a fresh 2026+ stamp is strictly greater than the sentinel.
    assert row["completed_at"] > _OLD  # fresh, NOT frozen at the failure time


async def test_batch_notes_only_rewrite_preserves_completed_at(db):
    """update_status_batch mirrors: idempotent terminal re-write preserves completed_at."""
    ids = [await follow_ups.create(db, **_BASE) for _ in range(2)]
    for fid in ids:
        await _force_terminal(db, fid, "completed")
    await follow_ups.update_status_batch(db, ids, "completed", resolution_notes="bulk note")
    for fid in ids:
        row = await follow_ups.get_by_id(db, fid)
        assert row["completed_at"] == _OLD
        assert row["resolution_notes"] == "bulk note"


async def test_batch_failed_to_completed_stamps_fresh(db):
    """update_status_batch: genuine failed→completed transition stamps fresh."""
    ids = [await follow_ups.create(db, **_BASE) for _ in range(2)]
    for fid in ids:
        await _force_terminal(db, fid, "failed")
    await follow_ups.update_status_batch(db, ids, "completed")
    for fid in ids:
        row = await follow_ups.get_by_id(db, fid)
        assert row["completed_at"] > _OLD


async def test_update_status_batch_rejects_invalid_status(db):
    fid = await follow_ups.create(db, **_BASE)
    with pytest.raises(ValueError):
        await follow_ups.update_status_batch(db, [fid], "cancelled")


# ─── PR3: exact-match domain scoping on the reader queries ───────────────────
# Each reader gains an optional exact-match `domain`. Two guarantees per reader:
#   (1) domain="user_world" returns ONLY user_world rows (NULL excluded);
#   (2) domain=None (or omitted) returns IDENTICAL rows to before — the
#       load-bearing backward-compat claim for every untouched caller.


async def _seed_pending_domains(db):
    """One pending follow-up per domain. Returns {domain_key: id}."""
    return {
        "internal": await follow_ups.create(
            db,
            **{**_BASE, "content": "internal item"},
            domain="internal",
        ),
        "user_world": await follow_ups.create(
            db,
            **{**_BASE, "content": "user item"},
            domain="user_world",
        ),
        "null": await follow_ups.create(
            db,
            **{**_BASE, "content": "unclassified item"},
        ),
    }


async def test_get_pending_domain_exact_match(db):
    ids = await _seed_pending_domains(db)
    scoped = {r["id"] for r in await follow_ups.get_pending(db, domain="user_world")}
    assert scoped == {ids["user_world"]}  # NULL + internal excluded


async def test_get_pending_domain_none_is_noop(db):
    ids = await _seed_pending_domains(db)
    explicit_none = {r["id"] for r in await follow_ups.get_pending(db, domain=None)}
    unscoped = {r["id"] for r in await follow_ups.get_pending(db)}
    assert explicit_none == unscoped == set(ids.values())


async def test_get_by_status_domain_exact_match(db):
    ids = await _seed_pending_domains(db)
    scoped = {r["id"] for r in await follow_ups.get_by_status(db, "pending", domain="user_world")}
    assert scoped == {ids["user_world"]}
    unscoped = {r["id"] for r in await follow_ups.get_by_status(db, "pending")}
    assert unscoped == set(ids.values())  # backward-compat no-op


async def test_get_actionable_domain_exact_match(db):
    ids = await _seed_pending_domains(db)
    scoped = {r["id"] for r in await follow_ups.get_actionable(db, domain="user_world")}
    assert scoped == {ids["user_world"]}
    unscoped = {r["id"] for r in await follow_ups.get_actionable(db)}
    assert unscoped == set(ids.values())  # backward-compat no-op


async def test_get_recently_completed_domain_exact_match(db):
    int_id = await follow_ups.create(
        db,
        **{**_BASE, "content": "int done"},
        domain="internal",
    )
    uw_id = await follow_ups.create(
        db,
        **{**_BASE, "content": "uw done"},
        domain="user_world",
    )
    null_id = await follow_ups.create(db, **{**_BASE, "content": "null done"})
    await follow_ups.update_status(db, int_id, "completed")
    await follow_ups.update_status(db, uw_id, "completed")
    await follow_ups.update_status(db, null_id, "completed")

    scoped = [
        r["content"] for r in await follow_ups.get_recently_completed(db, domain="user_world")
    ]
    assert scoped == ["uw done"]  # internal + NULL excluded (NB: result has no domain col)
    unscoped = {r["content"] for r in await follow_ups.get_recently_completed(db)}
    assert unscoped == {"int done", "uw done", "null done"}  # NULL survives unscoped no-op


async def test_get_actionable_domain_excludes_pinned_internal(db):
    """A PINNED internal row is still excluded by domain='user_world'. Locks the
    PR3 decision that pinned/high-priority cross-domain items re-home to the
    cockpit, NOT the user (CEO) ego."""
    uw = await follow_ups.create(
        db,
        **{**_BASE, "content": "user item"},
        domain="user_world",
    )
    pinned_internal = await follow_ups.create(
        db,
        **{**_BASE, "content": "pinned internal"},
        domain="internal",
        pinned=True,
    )
    ids = {r["id"] for r in await follow_ups.get_actionable(db, domain="user_world")}
    assert ids == {uw}
    assert pinned_internal not in ids


# ─── Cockpit: status exclusion + pin-first / actionability sort ──────────────


async def test_query_page_status_exclude_hides_terminal(db):
    """status_exclude drops the listed statuses (the cockpit 'hide done')."""
    keep = await follow_ups.create(db, **{**_BASE, "content": "still open"})
    done = await follow_ups.create(db, **{**_BASE, "content": "finished"})
    await follow_ups.update_status(db, done, status="completed")

    rows = await follow_ups.query_page(db, status_exclude=["completed", "failed"])
    ids = {r["id"] for r in rows}
    assert keep in ids and done not in ids
    assert await follow_ups.count_filtered(db, status_exclude=["completed", "failed"]) == 1


async def test_query_page_explicit_status_overrides_exclude(db):
    """An explicit status filter wins over status_exclude (mutually exclusive)."""
    done = await follow_ups.create(db, **{**_BASE, "content": "finished"})
    await follow_ups.update_status(db, done, status="completed")

    rows = await follow_ups.query_page(
        db,
        status="completed",
        status_exclude=["completed"],
    )
    assert {r["id"] for r in rows} == {done}


async def test_query_page_pinned_floats_to_top(db):
    """Pinned rows sort first regardless of the chosen sort key."""
    pinned_old = await follow_ups.create(db, **{**_BASE, "content": "pinned old"})
    await follow_ups.create(db, **{**_BASE, "content": "newer unpinned"})
    # Make the pinned row OLDER so a plain recency/priority sort would bury it.
    await db.execute(
        "UPDATE follow_ups SET pinned = 1, created_at = '2025-01-01T00:00:00+00:00' WHERE id = ?",
        (pinned_old,),
    )
    await db.commit()

    for sort in ("priority", "created_desc", "status", "source"):
        rows = await follow_ups.query_page(db, sort=sort)
        assert rows[0]["id"] == pinned_old, f"pinned not first under sort={sort}"


async def test_query_page_status_sort_ranks_by_actionability(db):
    """Status sort surfaces active work before terminal states (not A→Z)."""
    done = await follow_ups.create(db, **{**_BASE, "content": "done"})
    active = await follow_ups.create(db, **{**_BASE, "content": "active"})
    await follow_ups.update_status(db, done, status="completed")
    await follow_ups.update_status(db, active, status="in_progress")

    order = [r["id"] for r in await follow_ups.query_page(db, sort="status")]
    # Alphabetical 'completed' < 'in_progress' would invert this — the rank CASE
    # must put in_progress first.
    assert order.index(active) < order.index(done)


# ─── Inbox attention-marker decay (WATCH/BOOKMARK tabled lane) ────────────────


async def _make_marker(
    db,
    *,
    age_days: int,
    kind="tabled",
    source="inbox_evaluation",
    content="[WATCH] x",
    status="pending",
):
    """Create a follow-up, backdate created_at by *age_days*, set *status*."""
    fid = await follow_ups.create(
        db,
        source=source,
        content=content,
        reason="r",
        strategy="ego_judgment",
        priority="low",
        kind=kind,
    )
    from datetime import UTC, datetime, timedelta

    old = (datetime.now(UTC) - timedelta(days=age_days)).isoformat()
    await db.execute(
        "UPDATE follow_ups SET created_at = ?, status = ? WHERE id = ?",
        (old, status, fid),
    )
    await db.commit()
    return fid


async def test_decay_stale_inbox_markers_ages_out_old(db):
    """A tabled inbox marker older than the threshold is completed with a note."""
    fid = await _make_marker(db, age_days=61)

    count = await follow_ups.decay_stale_inbox_markers(db, older_than_days=60)
    assert count == 1
    row = await follow_ups.get_by_id(db, fid)
    assert row["status"] == "completed"
    assert row["completed_at"] is not None
    assert "decayed" in (row["resolution_notes"] or "")


async def test_decay_ages_out_blocked_marker(db):
    """Regression: a BLOCKED tabled marker must decay too, else it is immortal.

    purge_completed only reaps completed/failed (which carry completed_at); a
    blocked tabled row has no completed_at, so if decay skipped it (pending-only)
    nothing would ever reap it.
    """
    fid = await _make_marker(db, age_days=61, status="blocked")

    count = await follow_ups.decay_stale_inbox_markers(db, older_than_days=60)
    assert count == 1
    row = await follow_ups.get_by_id(db, fid)
    assert row["status"] == "completed"
    assert "decayed" in (row["resolution_notes"] or "")


async def test_decay_skips_terminal_markers(db):
    """Already completed/failed tabled markers are left to purge_completed."""
    done = await _make_marker(db, age_days=200, status="completed")
    failed = await _make_marker(db, age_days=200, status="failed")

    count = await follow_ups.decay_stale_inbox_markers(db, older_than_days=60)
    assert count == 0
    assert (await follow_ups.get_by_id(db, done))["status"] == "completed"
    assert (await follow_ups.get_by_id(db, failed))["status"] == "failed"


async def test_decay_keeps_recent_marker(db):
    """A tabled inbox marker younger than the threshold is untouched."""
    fid = await _make_marker(db, age_days=30)

    count = await follow_ups.decay_stale_inbox_markers(db, older_than_days=60)
    assert count == 0
    row = await follow_ups.get_by_id(db, fid)
    assert row["status"] == "pending"


async def test_decay_ignores_actionable_follow_up_lane(db):
    """An old ADOPT/ADAPT/EXPLORE follow_up (not tabled) is never decayed."""
    fid = await _make_marker(
        db,
        age_days=200,
        kind="follow_up",
        content="[ADAPT] x",
    )

    count = await follow_ups.decay_stale_inbox_markers(db, older_than_days=60)
    assert count == 0
    row = await follow_ups.get_by_id(db, fid)
    assert row["status"] == "pending"


async def test_decay_ignores_non_inbox_tabled(db):
    """A tabled marker from another source (e.g. a tracked bug) is never decayed."""
    fid = await _make_marker(db, age_days=200, source="manual_bug_tracker")

    count = await follow_ups.decay_stale_inbox_markers(db, older_than_days=60)
    assert count == 0
    row = await follow_ups.get_by_id(db, fid)
    assert row["status"] == "pending"


async def test_get_recently_resolved_excludes_tabled(db):
    """Decayed (completed) tabled markers must not read as ego-resolved work."""
    fu = await follow_ups.create(db, **_BASE)
    await follow_ups.update_status(db, fu, status="completed")
    marker = await follow_ups.create(db, **_BASE, kind="tabled")
    await follow_ups.update_status(db, marker, status="completed")

    ids = {r["id"] for r in await follow_ups.get_recently_resolved(db)}
    assert fu in ids
    assert marker not in ids

    ids_all = {r["id"] for r in await follow_ups.get_recently_resolved(db, include_tabled=True)}
    assert marker in ids_all


async def test_get_recently_completed_excludes_tabled(db):
    """The daily morning-report 'Completed (24h)' path also drops tabled.

    get_recently_completed selects content/resolution_notes (not id), so assert
    on the content of a decayed marker vs a genuinely-completed follow-up.
    """
    await follow_ups.create(db, **{**_BASE, "content": "real work done"})
    fu = (await follow_ups.get_pending(db))[0]["id"]
    await follow_ups.update_status(db, fu, status="completed")
    marker = await follow_ups.create(
        db,
        **{**_BASE, "content": "[BOOKMARK] decayed"},
        kind="tabled",
    )
    await follow_ups.update_status(db, marker, status="completed")

    contents = {r["content"] for r in await follow_ups.get_recently_completed(db)}
    assert "real work done" in contents
    assert "[BOOKMARK] decayed" not in contents

    contents_all = {
        r["content"] for r in await follow_ups.get_recently_completed(db, include_tabled=True)
    }
    assert "[BOOKMARK] decayed" in contents_all


# ─── d67c83c7: notes-only never touches status; reopen clears completed_at ────
# Two hazards fixed together: (1) update_notes writes ONLY notes/blocked cols —
# it must not re-apply a (possibly stale) status, which under Genesis's live
# concurrent writers silently reverts their status change (lost update); and
# (2) update_status clears completed_at on a transition BACK to a non-terminal
# state, so a row wrongly completed then corrected doesn't keep a lying stamp.


async def test_update_notes_leaves_status_and_completed_at_untouched(db):
    """update_notes writes only resolution_notes — status/completed_at unchanged."""
    fid = await follow_ups.create(db, **_BASE)
    await db.execute("UPDATE follow_ups SET status = 'in_progress' WHERE id = ?", (fid,))
    await db.commit()
    assert await follow_ups.update_notes(db, fid, resolution_notes="progress note")
    row = await follow_ups.get_by_id(db, fid)
    assert row["status"] == "in_progress"  # NOT reverted/clobbered
    assert row["resolution_notes"] == "progress note"
    assert row["completed_at"] is None


async def test_update_notes_blocked_reason_only(db):
    """update_notes can set blocked_reason alone, still not touching status."""
    fid = await follow_ups.create(db, **_BASE)
    assert await follow_ups.update_notes(db, fid, blocked_reason="waiting on X")
    row = await follow_ups.get_by_id(db, fid)
    assert row["status"] == "pending"
    assert row["blocked_reason"] == "waiting on X"


async def test_update_notes_noop_when_nothing_given(db):
    """No notes and no blocked_reason → no write, returns False."""
    fid = await follow_ups.create(db, **_BASE)
    assert await follow_ups.update_notes(db, fid) is False


async def test_update_status_reopen_clears_orphaned_completed_at(db):
    """completed→in_progress must NULL completed_at (the d67c83c7 orphan)."""
    fid = await follow_ups.create(db, **_BASE)
    await _force_terminal(db, fid, "completed")  # completed_at = _OLD
    await follow_ups.update_status(db, fid, "in_progress")
    row = await follow_ups.get_by_id(db, fid)
    assert row["status"] == "in_progress"
    assert row["completed_at"] is None  # orphan cleared


async def test_update_status_batch_reopen_clears_completed_at(db):
    """Batch reopen mirrors: a non-terminal batch transition clears completed_at."""
    ids = [await follow_ups.create(db, **_BASE) for _ in range(2)]
    for fid in ids:
        await _force_terminal(db, fid, "completed")
    await follow_ups.update_status_batch(db, ids, "pending")
    for fid in ids:
        row = await follow_ups.get_by_id(db, fid)
        assert row["status"] == "pending"
        assert row["completed_at"] is None


# ── source_session provenance (the 513/513-NULL fix) ─────────────────────────
# The column existed, a consumer read it (repo_pulse_worker's item_session_id),
# and NOTHING populated it: 513/513 live rows NULL across all four sources.
# The contract: explicit param > runtime ContextVar > honest NULL. Never guessed.


async def test_source_session_defaults_from_the_runtime_contextvar(db):
    from genesis.observability.session_context import set_session_id

    set_session_id("11111111-2222-3333-4444-555555555555")
    try:
        fid = await follow_ups.create(
            db, content="scoped work", source="foreground_session", strategy="ego_judgment"
        )
    finally:
        set_session_id(None)
    row = await follow_ups.get_by_id(db, fid)
    assert row["source_session"] == "11111111-2222-3333-4444-555555555555"


async def test_source_session_is_null_when_no_scope_and_no_param(db):
    """Honest NULL: a caller with no session scope stores nothing, never a guess."""
    from genesis.observability.session_context import set_session_id

    set_session_id(None)  # explicit: the ContextVar must read empty here
    fid = await follow_ups.create(
        db, content="scopeless work", source="surplus_ideation", strategy="surplus_task"
    )
    row = await follow_ups.get_by_id(db, fid)
    assert row["source_session"] is None


async def test_an_explicit_source_session_beats_the_contextvar(db):
    """The param is the deterministic hand-off (inbox passes the EVALUATED
    session's id, not its own scope); the ContextVar is only the fallback."""
    from genesis.observability.session_context import set_session_id

    set_session_id("99999999-8888-7777-6666-555555555555")
    try:
        fid = await follow_ups.create(
            db,
            content="hand-off",
            source="inbox_evaluation",
            strategy="ego_judgment",
            source_session="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        )
    finally:
        set_session_id(None)
    row = await follow_ups.get_by_id(db, fid)
    assert row["source_session"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


async def test_an_intended_null_is_not_overridden_by_an_active_scope(db):
    """None means NULL, even with the ContextVar set.

    Without the _UNSET sentinel this FAILED: `None` fell through to the
    ContextVar and stored the ambient id — so the MCP tool's "unresolvable
    prefix -> stored NULL" promise held only while the MCP process happened to
    never set a scope. A refusal to substitute must be expressible.
    """
    from genesis.observability.session_context import set_session_id

    set_session_id("77777777-6666-5555-4444-333333333333")
    try:
        fid = await follow_ups.create(
            db,
            content="provenance refused",
            source="foreground_session",
            strategy="ego_judgment",
            source_session=None,
        )
    finally:
        set_session_id(None)
    row = await follow_ups.get_by_id(db, fid)
    assert row["source_session"] is None


async def test_an_empty_string_session_id_normalizes_to_null(db):
    """"" is not provenance: degraded CC results construct CCOutput with
    session_id="" on three invoker paths, and "" is invisible to IS NULL
    consumers. Normalized at the crud chokepoint so no call site has to
    remember an `or None` (one already forgot)."""
    fid = await follow_ups.create(
        db,
        content="degraded result",
        source="task_executor",
        strategy="ego_judgment",
        source_session="",
    )
    row = await follow_ups.get_by_id(db, fid)
    assert row["source_session"] is None



# ── retire_by_dedup_keys: superseded-owner retirement (inbox BUILD fallback) ──


async def test_retire_by_dedup_keys_completes_pending_rows_with_note(db):
    """pending rows matching a key are completed, note appended, never deleted;
    both lanes (follow_up and tabled) and pinned rows are covered."""
    pinned = await follow_ups.create(db, **_BASE, pinned=True, dedup_key="k-pin")
    plain = await follow_ups.create(db, **_BASE, dedup_key="k-plain")
    tabled = await follow_ups.create(db, **_BASE, kind="tabled", dedup_key="k-tab")
    await follow_ups.update_notes(db, pinned, resolution_notes="earlier note")

    n = await follow_ups.retire_by_dedup_keys(
        db, ["k-pin", "k-plain", "k-tab"], note="Retired: owner moved",
    )
    assert n == 3
    for fid in (pinned, plain, tabled):
        row = await follow_ups.get_by_id(db, fid)
        assert row is not None
        assert row["status"] == "completed"
        assert row["completed_at"]
        assert "Retired: owner moved" in row["resolution_notes"]
    assert "earlier note" in (await follow_ups.get_by_id(db, pinned))["resolution_notes"]


async def test_retire_by_dedup_keys_leaves_moved_and_unmatched_rows(db):
    """Any row someone moved off pending (blocked/failed/in_progress/scheduled/
    completed) and a row with a different key are left exactly as they were."""
    moved = {}
    for i, status in enumerate(("blocked", "failed", "in_progress", "scheduled")):
        fid = await follow_ups.create(db, **_BASE, dedup_key=f"k{i}")
        await follow_ups.update_status(db, fid, status=status)
        moved[fid] = status
    done = await follow_ups.create(db, **_BASE, dedup_key="k-done")
    await follow_ups.update_status(db, done, status="completed", resolution_notes="user did it")
    other = await follow_ups.create(db, **_BASE, dedup_key="other")

    n = await follow_ups.retire_by_dedup_keys(
        db, [*(f"k{i}" for i in range(4)), "k-done", ""], note="Retired",
    )
    assert n == 0
    for fid, status in moved.items():
        assert (await follow_ups.get_by_id(db, fid))["status"] == status
    assert (await follow_ups.get_by_id(db, done))["resolution_notes"] == "user did it"
    assert (await follow_ups.get_by_id(db, other))["status"] == "pending"
    assert await follow_ups.retire_by_dedup_keys(db, [], note="x") == 0
