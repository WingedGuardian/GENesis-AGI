"""Tests for DeadLetterQueue."""

from datetime import UTC, datetime, timedelta

import pytest

from genesis.db.crud import dead_letter as dl_crud
from genesis.routing.dead_letter import DeadLetterQueue


@pytest.fixture
def clock():
    now = datetime(2026, 3, 4, 12, 0, 0, tzinfo=UTC)
    return lambda: now


@pytest.fixture
def dlq(db, clock):
    return DeadLetterQueue(db, clock=clock)


@pytest.mark.asyncio
async def test_enqueue_creates_record(dlq, db):
    item_id = await dlq.enqueue("llm_call", {"prompt": "hi"}, "anthropic", "rate_limit")
    row = await dl_crud.get_by_id(db, item_id)
    assert row is not None
    assert row["operation_type"] == "llm_call"
    assert row["status"] == "pending"
    assert row["target_provider"] == "anthropic"


@pytest.mark.asyncio
async def test_enqueue_string_payload(dlq, db):
    item_id = await dlq.enqueue("llm_call", "raw text", "openai", "timeout")
    row = await dl_crud.get_by_id(db, item_id)
    assert row["payload"] == "raw text"


@pytest.mark.asyncio
async def test_get_pending_count(dlq):
    await dlq.enqueue("a", "{}", "anthropic", "err")
    await dlq.enqueue("b", "{}", "openai", "err")
    await dlq.enqueue("c", "{}", "anthropic", "err")

    assert await dlq.get_pending_count() == 3
    assert await dlq.get_pending_count(target_provider="anthropic") == 2
    assert await dlq.get_pending_count(target_provider="openai") == 1


def test_the_replay_methods_are_gone():
    """#6119: nothing re-dispatches a dead-letter row. A replayed call's answer
    reached nobody, so the table is a record of failures and no more."""
    assert not hasattr(DeadLetterQueue, "redispatch")
    assert not hasattr(DeadLetterQueue, "replay_pending")


@pytest.mark.asyncio
async def test_exhausted_chain_rows_expire_after_their_ttl(db):
    """With replay gone, expiry is the only way a row leaves ``pending``."""
    then = datetime(2026, 3, 4, 12, 0, 0, tzinfo=UTC)
    written = DeadLetterQueue(db, clock=lambda: then)
    ids = [
        await written.enqueue(
            f"chain_exhausted:site_{i}",
            {"call_site_id": f"site_{i}", "messages": []},
            "all", "All providers exhausted",
        )
        for i in range(5)
    ]

    inside = DeadLetterQueue(db, clock=lambda: then + timedelta(hours=5))
    assert await inside.expire_old() == 0
    assert await inside.get_pending_count() == 5

    past = DeadLetterQueue(db, clock=lambda: then + timedelta(hours=7))
    assert await past.expire_old() == 5
    assert [(await dl_crud.get_by_id(db, i))["status"] for i in ids] == ["expired"] * 5
    assert await past.get_pending_count() == 0


@pytest.mark.asyncio
async def test_expire_old(db):
    old_time = datetime(2026, 3, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 3, 4, 12, 0, 0, tzinfo=UTC)

    dlq_old = DeadLetterQueue(db, clock=lambda: old_time)
    old_id = await dlq_old.enqueue("a", "{}", "anthropic", "err")

    dlq_new = DeadLetterQueue(db, clock=lambda: now)
    new_id = await dlq_new.enqueue("b", "{}", "anthropic", "err")

    expired = await dlq_new.expire_old(max_age_hours=72)
    assert expired == 1

    old_row = await dl_crud.get_by_id(db, old_id)
    assert old_row["status"] == "expired"

    new_row = await dl_crud.get_by_id(db, new_id)
    assert new_row["status"] == "pending"


@pytest.mark.asyncio
async def test_expire_old_paginates(db):
    """expire_old processes more than 50 items (query_pending limit)."""
    old_time = datetime(2026, 3, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 3, 4, 12, 0, 0, tzinfo=UTC)

    dlq_old = DeadLetterQueue(db, clock=lambda: old_time)
    for i in range(75):
        await dlq_old.enqueue(f"op_{i}", "{}", "provider", "err")

    dlq_now = DeadLetterQueue(db, clock=lambda: now)
    expired = await dlq_now.expire_old(max_age_hours=72)
    assert expired == 75
    assert await dlq_now.get_pending_count() == 0


@pytest.mark.asyncio
async def test_expire_old_per_type_ttl(db):
    """Per-operation-type TTLs are applied correctly."""
    # 2h ago — expired for judge (1h TTL) but not for default (72h)
    two_hours_ago = datetime(2026, 3, 4, 10, 0, 0, tzinfo=UTC)
    now = datetime(2026, 3, 4, 12, 0, 0, tzinfo=UTC)

    dlq_old = DeadLetterQueue(db, clock=lambda: two_hours_ago)
    judge_id = await dlq_old.enqueue("chain_exhausted:judge", "{}", "prov", "err")
    chain_id = await dlq_old.enqueue("chain_exhausted:other", "{}", "prov", "err")
    default_id = await dlq_old.enqueue("llm_call", "{}", "prov", "err")

    dlq_now = DeadLetterQueue(db, clock=lambda: now)
    expired = await dlq_now.expire_old(max_age_hours=72)

    # judge (1h TTL) should be expired at 2h age
    assert (await dl_crud.get_by_id(db, judge_id))["status"] == "expired"
    # chain_exhausted (6h TTL) should NOT be expired at 2h age
    assert (await dl_crud.get_by_id(db, chain_id))["status"] == "pending"
    # default (72h TTL) should NOT be expired at 2h age
    assert (await dl_crud.get_by_id(db, default_id))["status"] == "pending"
    assert expired == 1


@pytest.mark.asyncio
async def test_expire_old_mixed_ttl_across_pages(db):
    """Expire items with short TTL even when preceded by fresh long-TTL items.

    Regression test: with mixed per-type TTLs across pages, fresh items
    with long TTLs must not cause early exit before reaching stale items
    with short TTLs on later pages.
    """
    ten_hours_ago = datetime(2026, 3, 4, 2, 0, 0, tzinfo=UTC)
    now = datetime(2026, 3, 4, 12, 0, 0, tzinfo=UTC)

    dlq_old = DeadLetterQueue(db, clock=lambda: ten_hours_ago)
    # Fill first page (50+) with long-TTL items that won't expire
    for i in range(55):
        await dlq_old.enqueue(f"llm_call_{i}", "{}", "prov", "err")
    # Add short-TTL items that SHOULD expire (on second page)
    judge_ids = []
    for i in range(5):
        jid = await dlq_old.enqueue(f"chain_exhausted:judge_{i}", "{}", "prov", "err")
        judge_ids.append(jid)

    dlq_now = DeadLetterQueue(db, clock=lambda: now)
    expired = await dlq_now.expire_old(max_age_hours=72)

    # All judge items (1h TTL, 10h old) should be expired
    assert expired == 5
    for jid in judge_ids:
        assert (await dl_crud.get_by_id(db, jid))["status"] == "expired"
