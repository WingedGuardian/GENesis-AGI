"""Tests for observations CRUD."""

import sqlite3

import pytest

from genesis.db.crud import observations

_COMMON = dict(
    source="sensor",
    type="metric",
    content="cpu at 90%",
    priority="high",
    created_at="2026-01-01T00:00:00",
)


async def test_create_and_get(db):
    rid = await observations.create(db, id="o1", **_COMMON)
    assert rid == "o1"
    row = await observations.get_by_id(db, "o1")
    assert row is not None
    assert row["priority"] == "high"


async def test_get_nonexistent(db):
    assert await observations.get_by_id(db, "nope") is None


# ── WS-3 write-boundary origin stamping (fail-closed) ───────────────────────


async def test_create_stamps_origin_from_source(db, monkeypatch):
    """create() derives origin from the source when no env/explicit is set:
    known-external → external_untrusted, known-first-party → first_party,
    unknown → NULL (fail-closed)."""
    monkeypatch.delenv("GENESIS_SESSION_ORIGIN", raising=False)
    await observations.create(db, id="oc_ext", **{**_COMMON, "source": "recon"})
    await observations.create(db, id="oc_fp", **{**_COMMON, "source": "awareness_loop"})
    await observations.create(db, id="oc_null", **{**_COMMON, "source": "brand_new_writer_xyz"})
    assert (await observations.get_by_id(db, "oc_ext"))["origin_class"] == "external_untrusted"
    assert (await observations.get_by_id(db, "oc_fp"))["origin_class"] == "first_party"
    assert (await observations.get_by_id(db, "oc_null"))["origin_class"] is None


async def test_create_env_origin_is_forge_proof(db, monkeypatch):
    """An external-origin session's env outranks a forged internal source."""
    monkeypatch.setenv("GENESIS_SESSION_ORIGIN", "external_untrusted")
    await observations.create(db, id="oc_forge", **{**_COMMON, "source": "awareness_loop"})
    assert (await observations.get_by_id(db, "oc_forge"))["origin_class"] == "external_untrusted"


async def test_create_explicit_origin_wins(db, monkeypatch):
    monkeypatch.setenv("GENESIS_SESSION_ORIGIN", "external_untrusted")
    await observations.create(
        db, id="oc_explicit", origin_class="owner", **{**_COMMON, "source": "recon"}
    )
    assert (await observations.get_by_id(db, "oc_explicit"))["origin_class"] == "owner"


async def test_create_invalid_explicit_origin_raises(db, monkeypatch):
    monkeypatch.delenv("GENESIS_SESSION_ORIGIN", raising=False)
    with pytest.raises(ValueError, match="invalid origin_class"):
        await observations.create(db, id="oc_bad", origin_class="external", **_COMMON)


async def test_upsert_stamps_origin_from_source(db, monkeypatch):
    """upsert() applies the SAME fail-closed derivation as create() (regression
    guard: a removal of _resolve_origin from upsert must fail CI)."""
    monkeypatch.delenv("GENESIS_SESSION_ORIGIN", raising=False)
    await observations.upsert(db, id="ou_ext", **{**_COMMON, "source": "recon"})
    await observations.upsert(db, id="ou_null", **{**_COMMON, "source": "brand_new_writer_xyz"})
    assert (await observations.get_by_id(db, "ou_ext"))["origin_class"] == "external_untrusted"
    assert (await observations.get_by_id(db, "ou_null"))["origin_class"] is None


async def test_query_no_filters(db):
    await observations.create(db, id="o2", **_COMMON)
    rows = await observations.query(db)
    assert len(rows) >= 1


async def test_query_by_source(db):
    await observations.create(db, id="o3", **_COMMON)
    await observations.create(db, id="o4", **{**_COMMON, "source": "other"})
    rows = await observations.query(db, source="sensor")
    assert all(r["source"] == "sensor" for r in rows)


async def test_query_by_source_prefix(db):
    await observations.create(db, id="sp1", **{**_COMMON, "source": "session:abc-123"})
    await observations.create(db, id="sp2", **{**_COMMON, "source": "session:def-456"})
    await observations.create(db, id="sp3", **_COMMON)
    rows = await observations.query(db, source_prefix="session:")
    assert {r["id"] for r in rows} == {"sp1", "sp2"}


async def test_query_source_filters_mutually_exclusive(db):
    with pytest.raises(ValueError):
        await observations.query(db, source="a", source_prefix="b")
    with pytest.raises(ValueError):
        await observations.query(db, source_in=["a"], source_prefix="b")


async def test_distinct_unresolved_types_and_sources(db):
    await observations.create(db, id="du1", **_COMMON)
    await observations.create(db, id="du2", **{**_COMMON, "source": "session:abc"})
    await observations.create(db, id="du3", **{**_COMMON, "type": "anomaly"})
    await observations.resolve(db, "du3", resolved_at="2026-01-02T00:00:00", resolution_notes="")
    assert await observations.distinct_unresolved_types(db) == ["metric"]
    assert await observations.distinct_unresolved_sources(db) == ["sensor", "session:abc"]


async def test_count_unsurfaced_mirrors_get_unsurfaced(db):
    await observations.create(db, id="cu1", **_COMMON)  # counted
    await observations.create(
        db, id="cu2", **{**_COMMON, "priority": "low"}
    )  # excluded by priority
    await observations.create(
        db, id="cu3", **{**_COMMON, "type": "internal_thing"}
    )  # excluded by type
    await observations.create(db, id="cu4", **_COMMON)
    await observations.mark_surfaced(db, ["cu4"], "2026-01-02T00:00:00")  # surfaced
    await observations.create(db, id="cu5", **_COMMON)
    await observations.resolve(db, "cu5", resolved_at="2026-01-02T00:00:00", resolution_notes="")

    count = await observations.count_unsurfaced(
        db,
        priority_filter=("critical", "high", "medium"),
        exclude_types=("internal_thing",),
    )
    assert count == 1
    rows = await observations.get_unsurfaced(
        db,
        priority_filter=("critical", "high", "medium"),
        exclude_types=("internal_thing",),
        limit=100,
    )
    assert count == len(rows)
    assert await observations.count_unsurfaced(db, priority_filter=()) == 0


async def test_distinct_unresolved_sources_excludes_types(db):
    """A source whose unresolved rows are ALL excluded types must not appear."""
    await observations.create(db, id="dx1", **_COMMON)
    await observations.create(
        db, id="dx2", **{**_COMMON, "source": "session:abc", "type": "conversation_pivot"}
    )
    sources = await observations.distinct_unresolved_sources(
        db, exclude_types=("conversation_pivot",)
    )
    assert sources == ["sensor"]


async def test_query_by_priority(db):
    await observations.create(db, id="o5", **{**_COMMON, "priority": "low"})
    rows = await observations.query(db, priority="low")
    assert all(r["priority"] == "low" for r in rows)


async def test_query_by_resolved(db):
    await observations.create(db, id="o6", **_COMMON)
    rows = await observations.query(db, resolved=False)
    assert all(r["resolved"] == 0 for r in rows)


async def test_resolve(db):
    await observations.create(db, id="o7", **_COMMON)
    assert (
        await observations.resolve(db, "o7", resolved_at="2026-01-02", resolution_notes="fixed")
        is True
    )
    row = await observations.get_by_id(db, "o7")
    assert row["resolved"] == 1


async def test_resolve_nonexistent(db):
    assert await observations.resolve(db, "nope", resolved_at="x", resolution_notes="x") is False


async def test_resolve_by_content_hash(db):
    """resolve_by_content_hash resolves only rows matching source + content_hash."""
    await observations.create(
        db,
        id="pf-a",
        source="routing",
        type="provider_failure",
        content="provider a down",
        priority="high",
        created_at="2026-01-01T00:00:00",
        content_hash="hash-a",
    )
    await observations.create(
        db,
        id="pf-b",
        source="routing",
        type="provider_failure",
        content="provider b down",
        priority="high",
        created_at="2026-01-01T00:00:00",
        content_hash="hash-b",
    )
    n = await observations.resolve_by_content_hash(
        db,
        source="routing",
        content_hash="hash-a",
        resolved_at="2026-01-02",
        resolution_notes="recovered",
    )
    assert n == 1
    assert (await observations.get_by_id(db, "pf-a"))["resolved"] == 1
    assert (await observations.get_by_id(db, "pf-b"))["resolved"] == 0
    # Idempotent — re-running resolves nothing more.
    assert (
        await observations.resolve_by_content_hash(
            db,
            source="routing",
            content_hash="hash-a",
            resolved_at="2026-01-02",
            resolution_notes="recovered",
        )
        == 0
    )


async def test_increment_retrieved(db):
    await observations.create(db, id="o8", **_COMMON)
    assert await observations.increment_retrieved(db, "o8") is True
    row = await observations.get_by_id(db, "o8")
    assert row["retrieved_count"] == 1


async def test_increment_retrieved_nonexistent(db):
    assert await observations.increment_retrieved(db, "nope") is False


async def test_delete(db):
    await observations.create(db, id="o9", **_COMMON)
    assert await observations.delete(db, "o9") is True
    assert await observations.get_by_id(db, "o9") is None


async def test_delete_nonexistent(db):
    assert await observations.delete(db, "nope") is False


async def test_duplicate_id_raises(db):
    await observations.create(db, id="odup", **_COMMON)
    with pytest.raises(sqlite3.IntegrityError):
        await observations.create(db, id="odup", **_COMMON)


# ─── person_id tests ─────────────────────────────────────────────────────────


async def test_person_id_defaults_to_none(db):
    await observations.create(db, id="opid1", **_COMMON)
    row = await observations.get_by_id(db, "opid1")
    assert row["person_id"] is None


async def test_create_with_person_id(db):
    await observations.create(db, id="opid2", person_id="user-42", **_COMMON)
    row = await observations.get_by_id(db, "opid2")
    assert row["person_id"] == "user-42"


async def test_query_filters_by_person_id(db):
    await observations.create(db, id="opid3", person_id="alice", **_COMMON)
    await observations.create(db, id="opid4", person_id="bob", **_COMMON)
    rows = await observations.query(db, person_id="alice")
    assert len(rows) == 1
    assert rows[0]["id"] == "opid3"


async def test_query_by_category(db):
    await observations.create(db, id="ocat1", category="recon", **_COMMON)
    await observations.create(db, id="ocat2", category="learning", **_COMMON)
    rows = await observations.query(db, category="recon")
    assert len(rows) == 1
    assert rows[0]["id"] == "ocat1"


async def test_create_and_upsert_carry_origin_class(db):
    from genesis.db.crud import observations as obs

    await obs.create(
        db,
        id="o-ext",
        source="reflection",
        type="user_model_delta",
        content="{}",
        priority="medium",
        created_at="2026-01-01T00:00:00+00:00",
        origin_class="external_untrusted",
    )
    cur = await db.execute("SELECT origin_class FROM observations WHERE id='o-ext'")
    assert (await cur.fetchone())[0] == "external_untrusted"

    await obs.upsert(
        db,
        id="o-up",
        source="s",
        type="t",
        content="c",
        priority="low",
        created_at="2026-01-01T00:00:00+00:00",
        origin_class="first_party",
    )
    await obs.upsert(
        db,
        id="o-up",
        source="s",
        type="t",
        content="c2",
        priority="low",
        created_at="2026-01-01T00:00:00+00:00",
        origin_class="external_untrusted",
    )
    cur = await db.execute("SELECT origin_class, content FROM observations WHERE id='o-up'")
    row = await cur.fetchone()
    assert row[0] == "external_untrusted" and row[1] == "c2"  # conflict path updates


async def test_create_origin_class_defaults_null(db):
    from genesis.db.crud import observations as obs

    await obs.create(
        db,
        id="o-null",
        source="s",
        type="t",
        content="c",
        priority="low",
        created_at="2026-01-01T00:00:00+00:00",
    )
    cur = await db.execute("SELECT origin_class FROM observations WHERE id='o-null'")
    assert (await cur.fetchone())[0] is None


async def test_count_external_by_ids(db):
    from genesis.db.crud import observations as obs

    for oid, oc in [
        ("o-c1", "external_untrusted"),
        ("o-c2", "first_party"),
        ("o-c3", None),
        ("o-c4", "external_untrusted"),
    ]:
        await obs.create(
            db,
            id=oid,
            source="s",
            type="t",
            content="c",
            priority="low",
            created_at="2026-01-01T00:00:00+00:00",
            origin_class=oc,
        )
    # Only the external rows among the GIVEN ids count; NULL reads first-party.
    assert await obs.count_external_by_ids(db, ["o-c1", "o-c2", "o-c3"]) == 1
    assert await obs.count_external_by_ids(db, ["o-c1", "o-c4"]) == 2
    assert await obs.count_external_by_ids(db, ["o-c2", "o-c3"]) == 0
    assert await obs.count_external_by_ids(db, []) == 0
    assert await obs.count_external_by_ids(db, ["missing"]) == 0


def test_process_reaper_would_kill_ttl_registered(caplog):
    """The dry-run reaper emits `process_reaper_would_kill` (audit-trail
    counterpart to `process_reaper_kill`). It must be explicitly registered in
    _TTL_BY_TYPE so it resolves to a real TTL WITHOUT logging the recurring
    'Unknown observation type' warning on every reaper tick."""
    import logging
    from datetime import timedelta

    assert "process_reaper_would_kill" in observations._TTL_BY_TYPE
    with caplog.at_level(logging.WARNING, logger="genesis.db.crud.observations"):
        ttl = observations._compute_ttl("process_reaper_would_kill")
    assert ttl == timedelta(days=14)
    assert not any("Unknown observation type" in r.getMessage() for r in caplog.records), (
        "a registered type must not trigger the unknown-type warning"
    )


def test_connectivity_outage_internal_and_ttl_registered(caplog):
    """#2325: a runtime-minted connectivity observation must neither surface
    via the generic observation surfacers (morning report, dashboard,
    scheduler) nor log the recurring 'Unknown observation type' warning on
    every write — so it needs BOTH registrations, like
    `test_process_reaper_would_kill_ttl_registered` above."""
    import logging
    from datetime import timedelta

    assert "connectivity_outage" in observations.INTERNAL_OBS_TYPES
    assert "connectivity_outage" in observations._TTL_BY_TYPE
    with caplog.at_level(logging.WARNING, logger="genesis.db.crud.observations"):
        ttl = observations._compute_ttl("connectivity_outage")
    assert ttl == timedelta(days=3)
    assert not any("Unknown observation type" in r.getMessage() for r in caplog.records), (
        "a registered type must not trigger the unknown-type warning"
    )


def test_skill_proposal_ttl_is_60d_not_the_14d_default():
    """The propose-only human-review queue (`skill_proposal`) must NOT sit at the
    14-day default: `resolve_expired` runs live and would auto-resolve unreviewed
    proposals, silently emptying the only human-safety queue. 60d gives real
    review headroom."""
    from datetime import timedelta

    assert observations._compute_ttl("skill_proposal") == timedelta(days=60)


_GIT_ALERT = dict(
    source="git_health_monitor",
    type="infrastructure_alert",
    content="git alert",
    priority="critical",
    created_at="2026-01-01T00:00:00",
)


async def test_resolve_by_source_and_type_category_scoped(db):
    # cheap-scan alert, deep-scan alert, and a legacy row with NULL category
    await observations.create(db, id="g1", **{**_GIT_ALERT, "category": "git_cheap"})
    await observations.create(
        db, id="g2", **{**_GIT_ALERT, "category": "git_deep", "content": "deep alert"}
    )
    await observations.create(db, id="g3", **{**_GIT_ALERT, "content": "legacy alert"})

    n = await observations.resolve_by_source_and_type(
        db,
        source="git_health_monitor",
        type="infrastructure_alert",
        category="git_cheap",
        resolved_at="2026-01-02T00:00:00",
        resolution_notes="cheap probe passed",
    )

    # Only the matching-category row resolves; deep + legacy NULL stay open
    # (a passing structural probe must never clear a content-corruption alert).
    assert n == 1
    assert (await observations.get_by_id(db, "g1"))["resolved"] == 1
    assert (await observations.get_by_id(db, "g2"))["resolved"] == 0
    assert (await observations.get_by_id(db, "g3"))["resolved"] == 0


async def test_resolve_by_source_and_type_unscoped_clears_all_categories(db):
    await observations.create(db, id="g4", **{**_GIT_ALERT, "category": "git_cheap"})
    await observations.create(
        db, id="g5", **{**_GIT_ALERT, "category": "git_deep", "content": "deep alert"}
    )
    await observations.create(db, id="g6", **{**_GIT_ALERT, "content": "legacy alert"})

    n = await observations.resolve_by_source_and_type(
        db,
        source="git_health_monitor",
        type="infrastructure_alert",
        resolved_at="2026-01-02T00:00:00",
        resolution_notes="deep fsck passed",
    )

    # Unscoped (deep-verified) resolve clears every open git alert,
    # including pre-category legacy rows.
    assert n == 3
    for oid in ("g4", "g5", "g6"):
        assert (await observations.get_by_id(db, oid))["resolved"] == 1


async def test_skip_if_duplicate_is_atomic_single_statement(db):
    """The dedup INSERT must be one INSERT…WHERE NOT EXISTS statement, not a
    SELECT-then-INSERT — two processes can both pass a separate pre-check
    before either commits (Codex P2, PR #1085). With the atomic form, the
    second insert is a no-op regardless of interleaving."""
    r1 = await observations.create(
        db, id="atomic1", skip_if_duplicate=True, **_GIT_ALERT
    )
    r2 = await observations.create(
        db, id="atomic2", skip_if_duplicate=True, **_GIT_ALERT
    )
    assert r1 == "atomic1"
    assert r2 is None  # duplicate skipped
    cur = await db.execute(
        "SELECT count(*) FROM observations WHERE source = 'git_health_monitor'"
    )
    assert (await cur.fetchone())[0] == 1

    # After the first is resolved, an identical alert may be created again
    # (a recurrence after recovery is a NEW incident, not a duplicate).
    await observations.resolve(
        db, "atomic1", resolved_at="2026-01-02", resolution_notes="recovered"
    )
    r3 = await observations.create(
        db, id="atomic3", skip_if_duplicate=True, **_GIT_ALERT
    )
    assert r3 == "atomic3"


# ── WS-3 read-side origin gate (SAFE_SURFACING_ORIGINS / SAFE_ORIGIN_SQL) ────


def test_safe_surfacing_origins_match_constants():
    """The read-side trusted set is pinned equal to the provenance constants,
    and the raw-SQL fragment lists the same two literals (NULL-excluding)."""
    from genesis.db.crud.observations import (
        SAFE_ORIGIN_SQL,
        SAFE_SURFACING_ORIGINS,
    )
    from genesis.memory.provenance import ORIGIN_FIRST_PARTY, ORIGIN_OWNER

    assert SAFE_SURFACING_ORIGINS == (ORIGIN_OWNER, ORIGIN_FIRST_PARTY)
    assert SAFE_ORIGIN_SQL == "origin_class IN ('owner', 'first_party')"
    # external_untrusted must NOT be in the trusted set.
    assert "external_untrusted" not in SAFE_SURFACING_ORIGINS


async def test_query_origin_gate_excludes_external_and_null(db):
    """query(origin_class_in=SAFE_SURFACING_ORIGINS) keeps owner/first_party,
    drops external_untrusted AND NULL (fail-closed)."""
    from genesis.db.crud.observations import SAFE_SURFACING_ORIGINS

    base = dict(type="user_signal", content="c", priority="low")
    await observations.create(
        db, id="g_owner", origin_class="owner", source="s", created_at="2026-01-04", **base
    )
    await observations.create(
        db, id="g_fp", origin_class="first_party", source="s", created_at="2026-01-03", **base
    )
    await observations.create(
        db, id="g_ext", origin_class="external_untrusted", source="s", created_at="2026-01-02", **base
    )
    # NULL origin (unknown source, no env/explicit) — must be excluded too.
    import os

    os.environ.pop("GENESIS_SESSION_ORIGIN", None)
    await observations.create(
        db, id="g_null", source="brand_new_writer_xyz", created_at="2026-01-01", **base
    )

    rows = await observations.query(
        db, type="user_signal", origin_class_in=list(SAFE_SURFACING_ORIGINS), limit=50
    )
    ids = {r["id"] for r in rows}
    assert ids == {"g_owner", "g_fp"}, ids


async def test_safe_origin_sql_fragment_excludes_external_and_null(db):
    """The raw SAFE_ORIGIN_SQL predicate (used by essential_knowledge) has the
    same NULL-excluding semantics when embedded in a hand-built query."""
    from genesis.db.crud.observations import SAFE_ORIGIN_SQL

    base = dict(type="conversation_pivot", content="c", priority="low")
    await observations.create(
        db, id="p_owner", origin_class="owner", source="session:x", created_at="2026-01-02", **base
    )
    await observations.create(
        db, id="p_ext", origin_class="external_untrusted", source="session:y", created_at="2026-01-02", **base
    )
    import os

    os.environ.pop("GENESIS_SESSION_ORIGIN", None)
    await observations.create(
        db, id="p_null", source="brand_new_writer_xyz", created_at="2026-01-02", **base
    )

    cur = await db.execute(
        f"SELECT id FROM observations WHERE type='conversation_pivot' AND {SAFE_ORIGIN_SQL}"  # noqa: S608
    )
    ids = {r[0] for r in await cur.fetchall()}
    assert ids == {"p_owner"}, ids


async def test_dedup_is_scoped_by_origin(db):
    """WS-3 P2#5: skip_if_duplicate must not let a less-trusted duplicate suppress
    a more-trusted one — same source+content but different origin → both kept."""
    common = dict(type="task_detected", content="fix the login bug", priority="medium",
                  source="conversation_intent", created_at="2026-01-01T00:00:00",
                  skip_if_duplicate=True)
    # Gateway (external) request arrives first.
    r1 = await observations.create(db, id="dup_ext", origin_class="external_untrusted", **common)
    # Owner request, identical content+source, arrives second — must be recorded.
    r2 = await observations.create(db, id="dup_owner", origin_class="owner", **common)
    assert r1 == "dup_ext"
    assert r2 == "dup_owner", "owner request suppressed by earlier gateway duplicate"
    # A THIRD identical owner request IS a duplicate (same origin) → skipped.
    r3 = await observations.create(db, id="dup_owner2", origin_class="owner", **common)
    assert r3 is None


class TestUnresolvedByHash:
    """Hash-scoped oldest-first read — the outage-clock primitive."""

    async def _seed(self, db, id, hash_, created, resolved=0):
        from genesis.db.crud import observations
        await observations.create(
            db, id=id, person_id=None, type="provider_failure",
            content=f"row {id}", source="routing", priority="high",
            content_hash=hash_, created_at=created,
        )
        if resolved:
            await db.execute(
                "UPDATE observations SET resolved = 1 WHERE id = ?", (id,)
            )
            await db.commit()

    async def test_oldest_first_and_hash_scoped(self, db):
        from genesis.db.crud import observations
        await self._seed(db, "new", "hash-a", "2026-09-02T00:00:00+00:00")
        await self._seed(db, "old", "hash-a", "2026-08-28T00:00:00+00:00")
        await self._seed(db, "other", "hash-b", "2026-08-01T00:00:00+00:00")
        rows = await observations.unresolved_by_hash(
            db, source="routing", content_hash="hash-a",
        )
        assert [r["id"] for r in rows] == ["old", "new"], (
            "oldest first — a truncated read must keep the EARLIEST rows"
        )

    async def test_resolved_rows_are_excluded(self, db):
        from genesis.db.crud import observations
        await self._seed(db, "gone", "hash-c", "2026-08-28T00:00:00+00:00", resolved=1)
        await self._seed(db, "live", "hash-c", "2026-09-01T00:00:00+00:00")
        rows = await observations.unresolved_by_hash(
            db, source="routing", content_hash="hash-c",
        )
        assert [r["id"] for r in rows] == ["live"]

    async def test_limit_bounds_the_read(self, db):
        from genesis.db.crud import observations
        for i in range(4):
            await self._seed(db, f"r{i}", "hash-d", f"2026-08-2{i+1}T00:00:00+00:00")
        rows = await observations.unresolved_by_hash(
            db, source="routing", content_hash="hash-d", limit=2,
        )
        assert [r["id"] for r in rows] == ["r0", "r1"]
# ── one snapshot: the page and its denominator (PR #1639) ───────────────────


async def test_query_with_total_returns_the_unlimited_count_beside_the_page(db):
    """The denominator counts EVERY match, not the page.

    A caller that pages and then counts separately holds two snapshots of a WAL
    database with concurrent writers, and any claim relating the two — "showing
    15 of 42", "N older ones exist" — is then false in a way nothing detects.
    `COUNT(*) OVER ()` is evaluated over the same result set the LIMIT is
    applied to, so page and total cannot disagree.
    """
    for i in range(7):
        await observations.create(
            db, id=f"t{i}", **{**_COMMON, "created_at": f"2026-01-0{i + 1}T00:00:00"}
        )
    rows, total = await observations.query_with_total(db, resolved=False, limit=3)
    assert len(rows) == 3
    assert total == 7, "the total must count past the limit, or it is just len(rows)"


async def test_query_with_total_counts_only_what_the_filters_match(db):
    """The denominator is scoped by the SAME filters as the page. A total over
    the whole table would make every filtered digest claim truncation it does
    not have."""
    for i in range(4):
        await observations.create(db, id=f"u{i}", **{**_COMMON, "source": "sensor"})
    for i in range(3):
        await observations.create(db, id=f"v{i}", **{**_COMMON, "source": "other"})
    rows, total = await observations.query_with_total(db, source="sensor", limit=2)
    assert len(rows) == 2
    assert total == 4, "counted rows the filter excludes"


async def test_query_with_total_and_query_describe_the_same_population(db):
    """THE anti-drift lock. Both readers build their WHERE from one helper; a
    second hand-written clause would be free to diverge, and a divergence here
    reports a denominator for a DIFFERENT population than the rows — the exact
    defect the single snapshot exists to remove, one level down.

    Exercised across several filter shapes rather than one, because a copy
    typically drifts on the clause nobody re-read.
    """
    for i in range(5):
        await observations.create(
            db, id=f"w{i}", **{**_COMMON, "source": "sensor", "priority": "high"}
        )
    for i in range(2):
        await observations.create(
            db, id=f"x{i}", **{**_COMMON, "source": "other", "priority": "low"}
        )
    for filters in (
        {"resolved": False},
        {"source": "sensor"},
        {"priority": "low"},
        {"type": "metric"},
        {"source_prefix": "sen"},
        {"exclude_types": ("metric",)},
    ):
        plain = await observations.query(db, limit=50, **filters)
        paged, total = await observations.query_with_total(db, limit=50, **filters)
        assert [r["id"] for r in paged] == [r["id"] for r in plain], filters
        assert total == len(plain), filters


async def test_query_with_total_reports_zero_for_an_empty_match(db):
    """An empty page IS a complete answer, so zero is the honest total — there
    is no window to read a count off, and 'unknown' would be a lie."""
    rows, total = await observations.query_with_total(db, source="nothing-here", limit=5)
    assert rows == []
    assert total == 0


@pytest.mark.asyncio
async def test_query_with_total_keeps_the_denominator_for_a_zero_size_page(db):
    """A count-only caller must not mistake LIMIT 0 for an empty population."""
    await observations.create(db, id="count-1", **{**_COMMON, "content": "one"})
    await observations.create(db, id="count-2", **{**_COMMON, "content": "two"})

    rows, total = await observations.query_with_total(db, source="sensor", limit=0)

    assert rows == []
    assert total == 2


async def test_query_with_total_does_not_leak_its_counter_column(db):
    """`COUNT(*) OVER ()` needs a name in the SELECT, and callers spread these
    rows into dicts that reach a briefing and the dashboard. The column must not
    ride along as a phantom field."""
    await observations.create(db, id="y0", **_COMMON)
    rows, _total = await observations.query_with_total(db, limit=5)
    assert rows and "_total" not in rows[0]


async def test_query_with_total_issues_exactly_one_statement():
    """THE property, asserted directly rather than through its consequences.

    "One snapshot" is not observable from the VALUES in a quiescent test
    database — a two-statement implementation returns identical numbers here and
    diverges only when a writer commits between them. Counting the statements is
    what makes the invariant testable at all; without this, a later
    "optimisation" back to two queries passes every other test in this file
    while restoring the skew.

    Run against a recording stand-in rather than the real connection, because
    what is under test is the SHAPE of the call, not the SQL engine — the
    engine's own behaviour is covered by the real-database tests above.
    """

    class _Recorder:
        def __init__(self):
            self.statements: list[str] = []

        async def execute_fetchall(self, sql, params=None):
            self.statements.append(sql)
            return [{"id": "a", "content": "x", "_total": 9}]

    conn = _Recorder()
    rows, total = await observations.query_with_total(conn, resolved=False, limit=5)
    assert total == 9
    assert rows == [{"id": "a", "content": "x"}]
    assert len(conn.statements) == 1, (
        f"page and total came from {len(conn.statements)} snapshots: {conn.statements}"
    )
    assert "WITH matched AS MATERIALIZED" in conn.statements[0]
    assert "CROSS JOIN total" in conn.statements[0]



_HASHED = dict(
    source="tunnel_monitor",
    type="infrastructure_alert",
    category="tunnel_down",
    content="tunnel stuck",
    priority="critical",
    created_at="2026-01-01T00:00:00",
)


async def _hashed(db, oid, content_hash, **extra):
    await observations.create(
        db, id=oid, **{**_HASHED, "content": f"alert {oid}", "content_hash": content_hash, **extra}
    )


async def _open(db, oid) -> bool:
    return (await observations.get_by_id(db, oid))["resolved"] == 0


async def test_resolve_by_source_and_type_only_the_named_hashes(db):
    await _hashed(db, "h1", "hash-a")
    await _hashed(db, "h2", "hash-b")
    n = await observations.resolve_by_source_and_type(
        db,
        source="tunnel_monitor",
        type="infrastructure_alert",
        category="tunnel_down",
        content_hashes={"hash-a"},
        resolved_at="2026-01-02T00:00:00",
        resolution_notes="tunnel answers",
    )
    assert n == 1
    assert not await _open(db, "h1")
    assert await _open(db, "h2")


async def test_resolve_by_source_and_type_an_empty_hash_list_names_no_row(db):
    """An empty collection names no row, so nothing resolves: it must never be
    read as 'no hash filter', which would resolve every alert."""
    await _hashed(db, "h3", "hash-a")
    n = await observations.resolve_by_source_and_type(
        db,
        source="tunnel_monitor",
        type="infrastructure_alert",
        content_hashes=set(),
        resolved_at="2026-01-02T00:00:00",
        resolution_notes="x",
    )
    assert n == 0
    assert await _open(db, "h3")


async def test_resolve_by_source_and_type_excludes_and_filters_priority(db):
    await _hashed(db, "h4", "hash-a")
    await _hashed(db, "h5", "hash-b")
    await _hashed(db, "h6", "hash-c", priority="high")
    n = await observations.resolve_by_source_and_type(
        db,
        source="tunnel_monitor",
        type="infrastructure_alert",
        exclude_content_hashes=["hash-a"],
        priority="critical",
        resolved_at="2026-01-02T00:00:00",
        resolution_notes="left the tailnet",
    )
    assert n == 1
    assert await _open(db, "h4")  # excluded
    assert not await _open(db, "h5")
    assert await _open(db, "h6")  # other priority


async def test_latest_by_hash_sees_resolved_rows_and_picks_the_newest(db):
    assert await observations.latest_by_hash(db, source="tunnel_monitor", content_hash="hash-a") is None
    await _hashed(db, "old", "hash-a", created_at="2026-01-01T00:00:00")
    await _hashed(db, "new", "hash-a", created_at="2026-01-03T00:00:00")
    await observations.resolve(db, "new", resolved_at="2026-01-04T00:00:00", resolution_notes="ok")
    row = await observations.latest_by_hash(db, source="tunnel_monitor", content_hash="hash-a")
    assert row["id"] == "new" and row["resolved"] == 1
    assert await observations.latest_by_hash(db, source="other", content_hash="hash-a") is None


async def test_reopen_clears_the_resolution_and_keeps_surfaced_at(db):
    await _hashed(db, "r1", "hash-a")
    await observations.mark_surfaced(db, ["r1"], "2026-01-01T01:00:00")
    surfaced = (await observations.get_by_id(db, "r1"))["surfaced_at"]
    assert surfaced
    await observations.resolve(db, "r1", resolved_at="2026-01-02T00:00:00", resolution_notes="x")
    assert await observations.reopen(db, "r1", expires_at="2026-01-05T00:00:00") is True
    row = await observations.get_by_id(db, "r1")
    assert row["resolved"] == 0
    assert row["resolved_at"] is None and row["resolution_notes"] is None
    assert row["expires_at"] == "2026-01-05T00:00:00"
    assert row["surfaced_at"] == surfaced
    assert await observations.reopen(db, "r1") is False  # already open
    assert await observations.reopen(db, "missing") is False


async def _resume(db, content_hash="hash-a"):
    return await observations.resume_period(
        db,
        source="tunnel_monitor",
        type="infrastructure_alert",
        content_hash=content_hash,
    )


async def _set_notes(db, row_id, notes):
    """Resolve *row_id* with exactly *notes* (NULL included, which
    :func:`observations.resolve` cannot write)."""
    await db.execute(
        "UPDATE observations SET resolved = 1, resolved_at = '2026-01-04T00:00:00', "
        "resolution_notes = ? WHERE id = ?",
        (notes, row_id),
    )
    await db.commit()


async def _rekey(db, **kw):
    return await observations.rekey(
        db,
        source="tunnel_monitor",
        type="infrastructure_alert",
        from_hash="old-id",
        to_hash="new-id",
        **kw,
    )


async def _hash_of(db, row_id):
    return (await observations.get_by_id(db, row_id))["content_hash"]


async def test_resume_period_with_no_row_is_a_new_period(db):
    assert await _resume(db, "hash-none") is False


async def test_resume_period_with_the_newest_row_open_creates_nothing(db):
    await _hashed(db, "r1", "hash-a")
    assert await _resume(db) is True
    assert await _open(db, "r1")


@pytest.mark.parametrize("notes", ["auto-expired (TTL)", "auto-expired (TTL, migration sweep)"])
async def test_resume_period_reopens_a_ttl_closed_row_keeping_its_surfacing(db, notes):
    await _hashed(db, "r1", "hash-a")
    await observations.mark_surfaced(db, ["r1"], "2026-01-01T01:00:00")
    surfaced = (await observations.get_by_id(db, "r1"))["surfaced_at"]
    await _set_notes(db, "r1", notes)

    assert await _resume(db) is True

    row = await observations.get_by_id(db, "r1")
    assert row["resolved"] == 0
    assert row["resolved_at"] is None and row["resolution_notes"] is None
    assert row["expires_at"] > "2026-01-04"  # one TTL from now
    assert row["surfaced_at"] == surfaced  # already paged: does not page again
    assert row["surfaced_count"] == 1


@pytest.mark.parametrize("notes", ["", None, "seen", "merged", "gate re-enabled via a tick"])
async def test_resume_period_reopens_a_row_closed_before_it_was_surfaced(db, notes):
    """Whatever closed it, a row that never paged is reopened unsurfaced, so
    it still pages."""
    await _hashed(db, "r1", "hash-a")
    await _set_notes(db, "r1", notes)

    assert await _resume(db) is True

    row = await observations.get_by_id(db, "r1")
    assert row["resolved"] == 0 and row["resolution_notes"] is None
    assert row["surfaced_at"] is None


@pytest.mark.parametrize("notes", ["", None, "seen", "merged", "gate re-enabled via a tick"])
async def test_resume_period_keeps_a_row_closed_after_it_was_surfaced_quiet(db, notes):
    """Any close after the page silences the rest of the period, whoever
    closed it and whatever its notes say (owner ruling)."""
    await _hashed(db, "r1", "hash-a")
    await observations.mark_surfaced(db, ["r1"], "2026-01-01T01:00:00")
    await _set_notes(db, "r1", notes)

    assert await _resume(db) is True  # same period: the caller creates nothing

    row = await observations.get_by_id(db, "r1")
    assert row["resolved"] == 1
    assert row["resolution_notes"] == notes


async def test_resume_period_looks_only_at_the_newest_row(db):
    await _hashed(db, "old", "hash-a", created_at="2026-01-01T00:00:00")
    await _hashed(db, "new", "hash-a", created_at="2026-01-03T00:00:00")
    await observations.mark_surfaced(db, ["old", "new"], "2026-01-03T01:00:00")
    await _set_notes(db, "old", "auto-expired (TTL)")
    await _set_notes(db, "new", "seen")
    assert await _resume(db) is True
    assert not await _open(db, "old")  # an older TTL-closed row is not reopened
    assert not await _open(db, "new")

    # The other way round: a TTL-closed newest row is reopened over an older
    # closed one.
    await _hashed(db, "newest", "hash-a", created_at="2026-01-05T00:00:00")
    await _set_notes(db, "newest", "auto-expired (TTL)")
    assert await _resume(db) is True
    assert await _open(db, "newest")
    assert not await _open(db, "new")


async def test_rekey_moves_only_rows_of_the_priority(db):
    await _hashed(db, "crit", "old-id")
    await _hashed(db, "low", "old-id", priority="low")
    await _set_notes(db, "crit", "seen")

    assert await _rekey(db, priority="critical") == 1

    crit = await observations.get_by_id(db, "crit")
    assert crit["content_hash"] == "new-id" and crit["resolution_notes"] == "seen"
    assert await _hash_of(db, "low") == "old-id"


async def test_rekey_open_only_leaves_closed_rows(db):
    await _hashed(db, "open", "old-id")
    await _hashed(db, "closed", "old-id")
    await _set_notes(db, "closed", "auto-expired (TTL)")

    assert await _rekey(db, open_only=True) == 1

    assert await _hash_of(db, "open") == "new-id"
    assert await _hash_of(db, "closed") == "old-id"


async def test_rekey_unfiltered_moves_every_row_keeping_its_state(db):
    await _hashed(db, "open", "old-id")
    await _hashed(db, "closed", "old-id", priority="low")
    await observations.mark_surfaced(db, ["closed"], "2026-01-01T01:00:00")
    await _set_notes(db, "closed", "seen")
    await _hashed(db, "other", "other-id")

    assert await _rekey(db) == 2

    assert await _hash_of(db, "open") == "new-id" and await _open(db, "open")
    closed = await observations.get_by_id(db, "closed")
    assert closed["content_hash"] == "new-id"
    assert closed["resolution_notes"] == "seen" and closed["surfaced_at"] is not None
    assert await _hash_of(db, "other") == "other-id"
    # Nothing is left under the old identity: the next period starts clean.
    assert await _resume(db, "old-id") is False


class _Interleaved:
    """A connection whose first statement starting with *before* is preceded by
    one write from elsewhere: what another process does between two statements
    of a helper that commits after each one."""

    def __init__(self, db, before, elsewhere):
        self._db, self._before, self._elsewhere = db, before, elsewhere
        self.statements: list[str] = []
        self.fired = False

    async def execute(self, sql, params=()):
        if not self.fired and sql.lstrip().startswith(self._before):
            self.fired = True
            await self._elsewhere(self._db)
        self.statements.append(sql)
        return await self._db.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._db, name)


async def _end(db):
    return await observations.end_period(
        db,
        source="tunnel_monitor",
        type="infrastructure_alert",
        content_hash="live-id",
        ended_hash="ended-id",
        resolved_at="2026-01-06T00:00:00",
        resolution_notes="condition cleared",
    )


async def test_end_period_closes_the_open_rows_and_moves_every_row(db):
    await _hashed(db, "open", "live-id")
    await observations.mark_surfaced(db, ["open"], "2026-01-01T01:00:00")
    await _hashed(db, "closed", "live-id")
    await _set_notes(db, "closed", "seen")
    await _hashed(db, "other-hash", "other-id")
    await _hashed(db, "other-source", "live-id", source="other_monitor")
    await _hashed(db, "other-type", "live-id", type="observation")

    assert await _end(db) == 2

    row = await observations.get_by_id(db, "open")
    assert row["content_hash"] == "ended-id" and row["resolved"] == 1
    assert row["resolved_at"] == "2026-01-06T00:00:00"
    assert row["resolution_notes"] == "condition cleared"
    assert row["surfaced_at"] is not None and row["surfaced_count"] == 1
    # A row that was already closed keeps who closed it and when.
    row = await observations.get_by_id(db, "closed")
    assert row["content_hash"] == "ended-id" and row["resolved"] == 1
    assert row["resolved_at"] == "2026-01-04T00:00:00" and row["resolution_notes"] == "seen"
    for untouched in ("other-hash", "other-source", "other-type"):
        assert await _open(db, untouched)
    assert await _hash_of(db, "other-source") == "live-id"
    # Nothing is left under the live identity: the next period starts clean.
    assert await _resume(db, "live-id") is False


async def test_end_period_closes_an_open_row_left_under_the_ended_identity(db):
    """A row an earlier two-statement period end moved while it was still open
    is closed by the next period end; closed history there is not rewritten."""
    await _hashed(db, "stranded", "ended-id")
    await _hashed(db, "history", "ended-id")
    await _set_notes(db, "history", "seen")

    assert await _end(db) == 1

    row = await observations.get_by_id(db, "stranded")
    assert row["resolved"] == 1 and row["resolution_notes"] == "condition cleared"
    row = await observations.get_by_id(db, "history")
    assert row["resolved_at"] == "2026-01-04T00:00:00" and row["resolution_notes"] == "seen"


async def test_end_period_is_one_statement(db):
    """Nothing can commit between the close and the move when they are one
    statement: a second one is where a row created in between was moved open."""
    await _hashed(db, "open", "live-id")
    recorder = _Interleaved(db, "no statement starts like this", None)
    await observations.end_period(
        recorder,
        source="tunnel_monitor",
        type="infrastructure_alert",
        content_hash="live-id",
        ended_hash="ended-id",
        resolved_at="2026-01-06T00:00:00",
        resolution_notes="condition cleared",
    )
    assert len(recorder.statements) == 1, recorder.statements


_REOPEN = "UPDATE observations SET resolved = 0"


async def test_resume_period_leaves_a_row_whose_period_ended_under_it(db):
    """Another writer ends the period between the read and the reopen: the row
    has left the identity it was read under and stays closed."""
    await _hashed(db, "r1", "hash-a")
    await _set_notes(db, "r1", "auto-expired (TTL)")

    async def _period_ends(real):
        await observations.rekey(
            real,
            source="tunnel_monitor",
            type="infrastructure_alert",
            from_hash="hash-a",
            to_hash="hash-a:ended",
        )

    racing = _Interleaved(db, _REOPEN, _period_ends)
    assert await _resume(racing) is True  # the caller creates nothing this time
    assert racing.fired, "the reopen statement was never reached"

    row = await observations.get_by_id(db, "r1")
    assert row["content_hash"] == "hash-a:ended"
    assert row["resolved"] == 1 and row["resolution_notes"] == "auto-expired (TTL)"


async def test_resume_period_does_not_reopen_beside_a_row_opened_under_it(db):
    """Another writer opens this period's row between the read and the reopen:
    one open row, not two (two unsurfaced critical rows are two pages)."""
    await _hashed(db, "r1", "hash-a")
    await _set_notes(db, "r1", "seen")  # closed before it was surfaced

    async def _another_writer_opens(real):
        await _hashed(
            real, "r2", "hash-a", created_at="2026-01-05T00:00:00", skip_if_duplicate=True
        )

    racing = _Interleaved(db, _REOPEN, _another_writer_opens)
    assert await _resume(racing) is True
    assert racing.fired, "the reopen statement was never reached"

    assert not await _open(db, "r1")
    assert await _open(db, "r2")


async def test_refresh_open_expiry_priority_filter(db):
    await _hashed(db, "crit", "hash-a", expires_at="2026-01-02T00:00:00")
    await _hashed(db, "low", "hash-a", priority="low", expires_at="2026-01-02T00:00:00")

    assert (
        await observations.refresh_open_expiry(
            db,
            source="tunnel_monitor",
            type="infrastructure_alert",
            content_hash="hash-a",
            priority="critical",
        )
        == 1
    )

    assert (await observations.get_by_id(db, "crit"))["expires_at"] > "2026-01-04"
    assert (await observations.get_by_id(db, "low"))["expires_at"] == "2026-01-02T00:00:00"


async def test_set_expires_at_moves_only_an_open_row(db):
    await _hashed(db, "e1", "hash-a")
    assert await observations.set_expires_at(db, "e1", "2026-01-09T00:00:00") is True
    assert (await observations.get_by_id(db, "e1"))["expires_at"] == "2026-01-09T00:00:00"
    await observations.resolve(db, "e1", resolved_at="2026-01-02T00:00:00", resolution_notes="x")
    assert await observations.set_expires_at(db, "e1", "2026-02-01T00:00:00") is False
    assert (await observations.get_by_id(db, "e1"))["expires_at"] == "2026-01-09T00:00:00"


async def test_update_content_rewrites_only_an_open_row_and_keeps_surfacing(db):
    await _hashed(db, "c1", "hash-a")
    await observations.mark_surfaced(db, ["c1"], "2026-01-01T01:00:00")
    assert await observations.update_content(db, "c1", "new text") is True
    row = await observations.get_by_id(db, "c1")
    assert (row["content"], row["content_hash"], row["surfaced_at"]) == (
        "new text",
        "hash-a",
        "2026-01-01T01:00:00",
    )
    assert await observations.update_content(db, "c1", "new text") is False  # unchanged
    await observations.resolve(db, "c1", resolved_at="2026-01-02T00:00:00", resolution_notes="x")
    assert await observations.update_content(db, "c1", "later") is False


async def test_unsurfaced_among_reads_committed_state_on_the_shared_connection(tmp_path):
    """A mark written and not yet committed on the shared connection is not a
    mark yet: a rollback from another coroutine can still discard it (#4511)."""
    from genesis.db.connection import get_db
    from genesis.db.schema import create_all_tables

    db = await get_db(tmp_path / "shared.db", foreign_keys=False)
    try:
        await create_all_tables(db)
        await db.commit()
        await observations.create(db, id="o1", **{**_COMMON, "priority": "critical"})
        await db.execute(
            "UPDATE observations SET surfaced_at = ? WHERE id = ?", ("2026-01-01T00:05:00", "o1")
        )
        cur = await db.execute("SELECT surfaced_at FROM observations WHERE id = ?", ("o1",))
        assert (await cur.fetchone())[0] is not None, "the mark of the fixture is not pending"

        assert await observations.unsurfaced_among(db, ["o1", "no-such-row"]) == ["o1"]
        await db.commit()
        assert await observations.unsurfaced_among(db, ["o1"]) == []
    finally:
        await db.close()
