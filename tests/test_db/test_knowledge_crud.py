"""Tests for knowledge CRUD operations."""

import pytest

from genesis.db.crud import evolution_proposals, knowledge
from genesis.db.schema import create_all_tables


@pytest.fixture
async def db():
    import aiosqlite

    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = None
    await create_all_tables(conn)
    yield conn
    await conn.close()


# ─── knowledge.unit_ends_with ────────────────────────────────────────────────


async def test_unit_ends_with_matches_domain_writer_and_tail(db):
    await knowledge.insert(
        db,
        project_type="intel",
        domain="intelligence.github",
        source_doc="intake:github_landscape",
        concept="v1.0.1",
        body="notes\nSource: https://example.com/r/v1.0\nmore\nSource: https://example.com/r/v1.0.1",
    )
    kw = {"domain": "intelligence.github", "source_doc": "intake:github_landscape"}
    tail = "\nSource: https://example.com/r/v1.0.1"
    assert await knowledge.unit_ends_with(db, tail=tail, **kw)
    # v1.0's line is in the body, but not at its end, so it never counts as stored
    # (a substring match would say it does).
    assert not await knowledge.unit_ends_with(
        db, tail="\nSource: https://example.com/r/v1.0", **kw
    )
    # Another writer or another domain never counts.
    assert not await knowledge.unit_ends_with(
        db, tail=tail, domain="intelligence.github", source_doc="manual"
    )
    assert not await knowledge.unit_ends_with(
        db, tail=tail, domain="other", source_doc="intake:github_landscape"
    )


# ─── knowledge.insert / get ──────────────────────────────────────────────────


async def test_insert_and_get(db):
    uid = await knowledge.insert(
        db,
        project_type="cloud-eng",
        domain="aws-vpc",
        source_doc="module-3",
        concept="VPC Subnet Config",
        body="A VPC subnet is a subdivision of the VPC CIDR range.",
    )
    assert uid  # non-empty string
    row = await knowledge.get(db, uid)
    assert row is not None
    assert row["project_type"] == "cloud-eng"
    assert row["domain"] == "aws-vpc"
    assert row["concept"] == "VPC Subnet Config"
    assert row["confidence"] == 0.85


async def test_get_nonexistent(db):
    assert await knowledge.get(db, "nonexistent") is None


async def test_get_by_qdrant_ids_maps_on_qdrant_id_not_pk(db):
    """The helper keys on qdrant_id, not the primary key — the whole point.

    A retriever result's memory_id is the Qdrant point ID, which equals
    knowledge_units.qdrant_id and is a DIFFERENT UUID from the primary key.
    Looking a vector hit up by primary key (knowledge.get) matches nothing;
    this helper must match on qdrant_id.
    """
    uid = await knowledge.insert(
        db,
        project_type="reference",
        domain="reference.network",
        source_doc="t",
        concept="host login",
        body="ssh host",
        qdrant_id="qd-point-1",
    )
    assert uid != "qd-point-1"  # the two id spaces are distinct

    # Maps by qdrant_id → list of rows, keyed by qdrant_id.
    by_qdrant = await knowledge.get_by_qdrant_ids(db, ["qd-point-1"])
    assert set(by_qdrant) == {"qd-point-1"}
    assert [r["id"] for r in by_qdrant["qd-point-1"]] == [uid]

    # The primary key is NOT a qdrant_id → no match (the exact prod failure).
    assert await knowledge.get_by_qdrant_ids(db, [uid]) == {}


async def test_get_by_qdrant_ids_preserves_shared_point(db):
    """Two units sharing one Qdrant point are BOTH returned, never collapsed.

    MemoryStore.store dedups identical content to a single Qdrant point, so two
    units with the same body but different (project_type, domain, concept) keys
    share a qdrant_id (the column is not UNIQUE). Collapsing to one row would
    silently drop the other and could resolve a vector hit to the wrong unit.
    """
    uid_a = await knowledge.insert(
        db, project_type="reference", domain="reference.url", source_doc="t",
        concept="entry A", body="same body", qdrant_id="shared-point",
    )
    uid_b = await knowledge.insert(
        db, project_type="genesis-infra", domain="claude-code", source_doc="t",
        concept="entry B", body="same body", qdrant_id="shared-point",
    )
    by_qdrant = await knowledge.get_by_qdrant_ids(db, ["shared-point"])
    assert set(by_qdrant) == {"shared-point"}
    assert {r["id"] for r in by_qdrant["shared-point"]} == {uid_a, uid_b}


async def test_get_by_qdrant_ids_empty_and_missing(db):
    assert await knowledge.get_by_qdrant_ids(db, []) == {}
    assert await knowledge.get_by_qdrant_ids(db, ["nope1", "nope2"]) == {}


async def test_insert_with_all_fields(db):
    uid = await knowledge.insert(
        db,
        project_type="ml",
        domain="transformers",
        source_doc="course-1",
        concept="Attention",
        body="Self-attention computes...",
        source_platform="thinkific",
        section_title="Module 5",
        relationships='["embeddings", "positional-encoding"]',
        caveats='["simplified explanation"]',
        tags='["ml", "attention"]',
        confidence=0.92,
        source_date="2026-01-15",
        embedding_model="qwen3-embedding:0.6b",
        source_pipeline="curated",
        purpose='["resume-prep"]',
        ingestion_source="/home/user/docs/course.pdf",
    )
    row = await knowledge.get(db, uid)
    assert row["source_platform"] == "thinkific"
    assert row["confidence"] == 0.92
    assert '"ml"' in row["tags"]
    assert row["source_pipeline"] == "curated"
    assert row["purpose"] == '["resume-prep"]'
    assert row["ingestion_source"] == "/home/user/docs/course.pdf"


# ─── knowledge.search_fts ────────────────────────────────────────────────────


async def test_fts_search(db):
    await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m1",
        concept="VPC", body="Virtual Private Cloud for network isolation",
    )
    await knowledge.insert(
        db, project_type="cloud", domain="gcp", source_doc="m2",
        concept="GKE", body="Google Kubernetes Engine for container orchestration",
    )

    results = await knowledge.search_fts(db, "network isolation")
    assert len(results) >= 1
    assert results[0]["concept"] == "VPC"


async def test_fts_search_or_fallback_on_partial_terms(db):
    # A term absent from the doc makes FTS5's implicit-AND return nothing; the
    # OR-fallback surfaces the row on the term(s) that DO match.
    await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m1",
        concept="VPC", body="Virtual Private Cloud for network isolation",
    )
    results = await knowledge.search_fts(db, "network nonexistentword")
    assert len(results) == 1
    assert results[0]["concept"] == "VPC"


async def test_fts_search_and_precise_when_all_present(db):
    # All terms present: the AND path already hits; fallback never fires.
    await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m1",
        concept="VPC", body="Virtual Private Cloud for network isolation",
    )
    results = await knowledge.search_fts(db, "network isolation")
    assert results[0]["concept"] == "VPC"


async def test_fts_search_with_project_filter(db):
    await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m1",
        concept="VPC", body="Virtual Private Cloud",
    )
    await knowledge.insert(
        db, project_type="ml", domain="nlp", source_doc="m2",
        concept="NLP Cloud", body="Cloud-based NLP services",
    )

    results = await knowledge.search_fts(db, "cloud", project="ml")
    assert all(r["project_type"] == "ml" for r in results)


async def test_fts_search_with_domain_filter(db):
    await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m1",
        concept="VPC", body="AWS networking",
    )
    await knowledge.insert(
        db, project_type="cloud", domain="gcp", source_doc="m2",
        concept="VPC", body="GCP networking",
    )

    results = await knowledge.search_fts(db, "networking", domain="gcp")
    assert all(r["domain"] == "gcp" for r in results)


async def test_fts_search_returns_source_pipeline(db):
    await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m1",
        concept="VPC", body="Virtual Private Cloud for network isolation",
        source_pipeline="curated",
    )
    results = await knowledge.search_fts(db, "network isolation")
    assert len(results) >= 1
    assert results[0]["source_pipeline"] == "curated"


# ─── knowledge.stats ─────────────────────────────────────────────────────────


async def test_stats_empty(db):
    s = await knowledge.stats(db)
    assert s["total"] == 0
    assert s["by_domain"] == {}


async def test_stats_with_data(db):
    await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m1",
        concept="VPC", body="vpc", source_pipeline="curated",
    )
    await knowledge.insert(
        db, project_type="cloud", domain="gcp", source_doc="m2",
        concept="GKE", body="gke", source_pipeline="recon",
    )
    await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m3",
        concept="S3", body="s3",
    )

    s = await knowledge.stats(db)
    assert s["total"] == 3
    assert s["by_domain"]["aws"] == 2
    assert s["by_domain"]["gcp"] == 1
    assert s["by_tier"]["curated"] == 1
    assert s["by_tier"]["recon"] == 1
    assert s["by_tier"]["unknown"] == 1


async def test_stats_filtered_by_project(db):
    await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m1",
        concept="VPC", body="vpc",
    )
    await knowledge.insert(
        db, project_type="ml", domain="nlp", source_doc="m2",
        concept="NLP", body="nlp",
    )

    s = await knowledge.stats(db, project="cloud")
    assert s["total"] == 1


# ─── knowledge.increment_retrieved_batch ─────────────────────────────────────


async def test_increment_retrieved_batch_by_qdrant_id(db):
    """Incrementing by qdrant_id (not id) bumps retrieved_count."""
    uid = await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m1",
        concept="VPC", body="vpc", qdrant_id="qdrant-point-1",
    )
    count = await knowledge.increment_retrieved_batch(db, ["qdrant-point-1"])
    assert count == 1
    row = await knowledge.get(db, uid)
    assert row["retrieved_count"] == 1


async def test_increment_retrieved_batch_multiple(db):
    """Batch increment touches all matching rows."""
    await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m1",
        concept="VPC", body="vpc", qdrant_id="qp-1",
    )
    await knowledge.insert(
        db, project_type="cloud", domain="gcp", source_doc="m2",
        concept="GKE", body="gke", qdrant_id="qp-2",
    )
    count = await knowledge.increment_retrieved_batch(db, ["qp-1", "qp-2"])
    assert count == 2


async def test_increment_retrieved_batch_empty_list(db):
    """Empty list returns 0 without errors."""
    count = await knowledge.increment_retrieved_batch(db, [])
    assert count == 0


async def test_increment_retrieved_batch_nonexistent_id(db):
    """Non-matching qdrant_ids are silently skipped."""
    count = await knowledge.increment_retrieved_batch(db, ["no-such-id"])
    assert count == 0


# ─── knowledge.delete ────────────────────────────────────────────────────────


async def test_delete(db):
    uid = await knowledge.insert(
        db, project_type="cloud", domain="aws", source_doc="m1",
        concept="VPC", body="vpc content for testing deletion",
    )
    assert await knowledge.delete(db, uid)
    assert await knowledge.get(db, uid) is None

    # FTS should also be cleared
    results = await knowledge.search_fts(db, "vpc content")
    assert len(results) == 0


async def test_delete_nonexistent(db):
    assert not await knowledge.delete(db, "nonexistent")


# ─── knowledge.find_by_unique_key ────────────────────────────────────────────


# A credential body as #2426 writes it: the value held out of the indexed text.
_HELD = f"[reference.credentials] HobbyForum login\n\nforum creds\n\nValue: {knowledge.SECRET_PLACEHOLDER}"


async def test_find_by_unique_key_hit(db):
    # A credential row commits only beside its secret, so it is written by
    # upsert, which holds the value (insert() has none to hold, and is refused).
    uid, _ = await knowledge.upsert(
        db, project_type="reference", domain="reference.credentials",
        source_doc="manual", concept="HobbyForum login",
        body=_HELD, secret_value="fake-forum-pass-1",
    )
    row = await knowledge.find_by_unique_key(
        db, project_type="reference", domain="reference.credentials",
        concept="HobbyForum login",
    )
    assert row is not None
    assert row["id"] == uid
    assert row["body"] == _HELD


async def test_find_by_unique_key_miss(db):
    row = await knowledge.find_by_unique_key(
        db, project_type="reference", domain="reference.credentials",
        concept="nonexistent",
    )
    assert row is None


# ─── knowledge.upsert ────────────────────────────────────────────────────────


async def test_upsert_insert_path(db):
    uid, inserted = await knowledge.upsert(
        db, project_type="reference", domain="reference.urls",
        source_doc="session-a", concept="HobbyForum forum",
        body="https://forum.example-community.org — hobby community forum",
    )
    assert inserted is True
    assert uid
    row = await knowledge.get(db, uid)
    assert row is not None
    assert row["body"] == "https://forum.example-community.org — hobby community forum"


async def test_upsert_update_path_preserves_id(db):
    uid_a, inserted_a = await knowledge.upsert(
        db, project_type="reference", domain="reference.network",
        source_doc="session-a", concept="Container IP",
        body="${CONTAINER_IP:-localhost}",
    )
    assert inserted_a is True

    # Re-upsert with same unique key but updated body
    uid_b, inserted_b = await knowledge.upsert(
        db, project_type="reference", domain="reference.network",
        source_doc="session-b", concept="Container IP",
        body="${CONTAINER_IP:-localhost} (Incus container running Genesis runtime)",
    )
    assert inserted_b is False
    assert uid_b == uid_a  # stable id on conflict

    row = await knowledge.get(db, uid_b)
    assert row["body"] == "${CONTAINER_IP:-localhost} (Incus container running Genesis runtime)"
    assert row["source_doc"] == "session-b"


async def test_upsert_update_path_preserves_retrieved_count(db):
    uid, _ = await knowledge.upsert(
        db, project_type="reference", domain="reference.facts",
        source_doc="m1", concept="fact A", body="body v1",
    )
    # Manually bump retrieved_count to simulate retrieval activity
    await db.execute(
        "UPDATE knowledge_units SET retrieved_count = 5 WHERE id = ?",
        (uid,),
    )
    await db.commit()

    await knowledge.upsert(
        db, project_type="reference", domain="reference.facts",
        source_doc="m1", concept="fact A", body="body v2",
    )
    row = await knowledge.get(db, uid)
    assert row["retrieved_count"] == 5  # not reset on update
    assert row["body"] == "body v2"


async def test_upsert_fts_shadow_row_updated(db):
    uid, _ = await knowledge.upsert(
        db, project_type="reference", domain="reference.urls",
        source_doc="m1", concept="test url",
        body="first body text for full-text search",
    )
    # Probe a term UNIQUE to the old content ("first"; "body" survives into the
    # new content). Single-term so the OR-fallback can't resurface it — this
    # tests upsert-replacement precisely, not FTS AND/OR semantics.
    results_before = await knowledge.search_fts(db, "first")
    assert any(r["unit_id"] == uid for r in results_before)

    await knowledge.upsert(
        db, project_type="reference", domain="reference.urls",
        source_doc="m1", concept="test url",
        body="replacement body content indexed fresh",
    )
    results_old = await knowledge.search_fts(db, "first")
    # Old content no longer indexed (the unique old term is gone)
    assert not any(r["unit_id"] == uid for r in results_old)
    results_new = await knowledge.search_fts(db, "replacement body")
    assert any(r["unit_id"] == uid for r in results_new)


async def test_upsert_unique_constraint_on_insert(db):
    """Direct insert() should fail if a row already exists with the same unique key."""
    import aiosqlite

    await knowledge.insert(
        db, project_type="reference", domain="reference.urls",
        source_doc="m1", concept="already exists", body="first",
    )
    with pytest.raises(aiosqlite.IntegrityError):
        await knowledge.insert(
            db, project_type="reference", domain="reference.urls",
            source_doc="m2", concept="already exists", body="second",
        )


# ─── evolution_proposals ─────────────────────────────────────────────────────


async def test_proposal_create_and_get(db):
    pid = await evolution_proposals.create(
        db,
        proposal_type="soul_update",
        current_content="old content",
        proposed_change="new content",
        rationale="better phrasing",
    )
    row = await evolution_proposals.get(db, pid)
    assert row is not None
    assert row["status"] == "pending"
    assert row["proposal_type"] == "soul_update"
    assert row["rationale"] == "better phrasing"


async def test_proposal_update_status(db):
    pid = await evolution_proposals.create(
        db,
        proposal_type="steering_rule",
        current_content="old",
        proposed_change="new",
        rationale="reason",
    )
    assert await evolution_proposals.update_status(db, pid, "approved")
    row = await evolution_proposals.get(db, pid)
    assert row["status"] == "approved"
    assert row["reviewed_at"] is not None


async def test_proposal_list_pending(db):
    await evolution_proposals.create(
        db, proposal_type="a", current_content="x",
        proposed_change="y", rationale="z",
    )
    pid2 = await evolution_proposals.create(
        db, proposal_type="b", current_content="x",
        proposed_change="y", rationale="z",
    )
    await evolution_proposals.update_status(db, pid2, "approved")

    pending = await evolution_proposals.list_pending(db)
    assert len(pending) == 1
    assert pending[0]["proposal_type"] == "a"


async def test_proposal_list_pending_filters(db):
    """`since` and `proposal_type` filters narrow the pending list."""
    pid_a = await evolution_proposals.create(
        db, proposal_type="alpha", current_content="x",
        proposed_change="y", rationale="z",
    )
    pid_b = await evolution_proposals.create(
        db, proposal_type="beta", current_content="x",
        proposed_change="y", rationale="z",
    )

    # proposal_type filter
    alphas = await evolution_proposals.list_pending(db, proposal_type="alpha")
    assert len(alphas) == 1
    assert alphas[0]["id"] == pid_a

    betas = await evolution_proposals.list_pending(db, proposal_type="beta")
    assert len(betas) == 1
    assert betas[0]["id"] == pid_b

    # since filter — far-future timestamp filters everything out
    none = await evolution_proposals.list_pending(db, since="9999-01-01T00:00:00+00:00")
    assert none == []

    # since filter — far-past returns all pending
    all_pending = await evolution_proposals.list_pending(db, since="1970-01-01T00:00:00+00:00")
    assert len(all_pending) == 2

    # combined filters
    only_alpha = await evolution_proposals.list_pending(
        db, since="1970-01-01T00:00:00+00:00", proposal_type="alpha",
    )
    assert len(only_alpha) == 1
    assert only_alpha[0]["id"] == pid_a


# ─── WS-3 B4: search_fts carries stored origin_class ─────────────────────────


async def test_search_fts_carries_origin_class(db):
    await knowledge.upsert(
        db,
        project_type="research",
        domain="web",
        source_doc="crawl-1",
        concept="Zebra Migration Patterns",
        body="Zebra migration corridors shift with seasonal rainfall.",
        source_pipeline="crag_web",
        origin_class="external_untrusted",
    )
    await knowledge.upsert(
        db,
        project_type="research",
        domain="notes",
        source_doc="note-1",
        concept="Zebra Notes",
        body="Zebra observation summary written first-party.",
        source_pipeline="surplus",
        origin_class="first_party",
    )
    results = await knowledge.search_fts(db, "zebra")
    assert len(results) == 2
    by_concept = {r["concept"]: r for r in results}
    assert by_concept["Zebra Migration Patterns"]["origin_class"] == "external_untrusted"
    assert by_concept["Zebra Notes"]["origin_class"] == "first_party"
