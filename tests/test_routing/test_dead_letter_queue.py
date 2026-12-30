"""Tests for DeadLetterQueue."""

import uuid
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


# --- Retention of finished rows (#6157) --------------------------------------

_NOW = datetime(2026, 3, 4, 12, 0, 0, tzinfo=UTC)


async def _row(db, status: str, age: timedelta) -> str:
    """A dead-letter row in ``status``, written ``age`` before _NOW."""
    item_id = f"{status}-{uuid.uuid4().hex}"
    await dl_crud.create(
        db,
        id=item_id,
        operation_type="chain_exhausted:site",
        payload='{"messages": []}',
        target_provider="all",
        failure_reason="All providers exhausted",
        created_at=(_NOW - age).isoformat(),
        status=status,
    )
    return item_id


async def _ids(db) -> set[str]:
    cursor = await db.execute("SELECT id FROM dead_letter")
    return {r[0] for r in await cursor.fetchall()}


@pytest.mark.asyncio
async def test_prune_deletes_only_finished_rows_past_retention(db):
    gone = {
        await _row(db, "expired", timedelta(days=8)),
        await _row(db, "replayed", timedelta(days=30)),
    }
    kept = {
        await _row(db, "pending", timedelta(days=30)),
        await _row(db, "expired", timedelta(days=6)),
        await _row(db, "replayed", timedelta(days=6, hours=23)),
        await _row(db, "expired", timedelta(days=7)),  # exactly at the cutoff
        await _row(db, "archived", timedelta(days=30)),  # a status nobody named
    }

    result = await DeadLetterQueue(db, clock=lambda: _NOW).prune_finished()

    assert result.deleted == 2
    assert await _ids(db) == kept
    assert not gone & await _ids(db)


@pytest.mark.asyncio
async def test_prune_with_nothing_to_delete_runs_one_batch(db):
    await _row(db, "pending", timedelta(days=90))
    result = await DeadLetterQueue(db, clock=lambda: _NOW).prune_finished()
    assert (result.deleted, result.batches) == (0, 1)


@pytest.mark.asyncio
async def test_prune_runs_batches_until_a_short_one(db):
    for _ in range(5):
        await _row(db, "expired", timedelta(days=10))
    pending = await _row(db, "pending", timedelta(days=10))
    cutoff = (_NOW - timedelta(days=7)).isoformat()

    result = await dl_crud.prune_finished(db, created_before=cutoff, batch=2)

    assert (result.deleted, result.batches) == (5, 3)
    assert await _ids(db) == {pending}


@pytest.mark.asyncio
async def test_prune_a_full_last_batch_needs_one_more_empty_batch(db):
    for _ in range(4):
        await _row(db, "expired", timedelta(days=10))
    cutoff = (_NOW - timedelta(days=7)).isoformat()
    result = await dl_crud.prune_finished(db, created_before=cutoff, batch=2)
    assert (result.deleted, result.batches) == (4, 3)
    assert await _ids(db) == set()


@pytest.mark.asyncio
async def test_prune_rejects_a_batch_below_one(db):
    with pytest.raises(ValueError):
        await dl_crud.prune_finished(db, created_before=_NOW.isoformat(), batch=0)


class _Recorder:
    """Records each SQL statement, and the connection's ``secure_delete`` value
    at the moment each DELETE runs. Optionally fails the first DELETE."""

    def __init__(self, db, *, fail_delete: bool = False):
        self._db = db
        self._fail = fail_delete
        self.secure_at_delete: list[int] = []

    async def _secure(self) -> int:
        cursor = await self._db.execute("PRAGMA secure_delete")
        return int((await cursor.fetchone())[0])

    async def execute(self, sql, *args):
        if sql.startswith("DELETE"):
            self.secure_at_delete.append(await self._secure())
            if self._fail:
                raise RuntimeError("disk I/O error")
        return await self._db.execute(sql, *args)

    async def commit(self):
        await self._db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_delete", [False, True])
async def test_prune_wipes_freed_pages_and_restores_the_setting(db, fail_delete):
    await db.execute("PRAGMA secure_delete = OFF")
    await _row(db, "expired", timedelta(days=10))
    recorder = _Recorder(db, fail_delete=fail_delete)
    cutoff = (_NOW - timedelta(days=7)).isoformat()

    if fail_delete:
        with pytest.raises(RuntimeError):
            await dl_crud.prune_finished(recorder, created_before=cutoff)
    else:
        await dl_crud.prune_finished(recorder, created_before=cutoff)

    assert recorder.secure_at_delete and set(recorder.secure_at_delete) == {1}
    assert await recorder._secure() == 0


class _SettingLostOnCommit(_Recorder):
    """Each commit leaves the connection at secure_delete=0, as a replacement
    connection opened after repeated lock errors would be."""

    async def commit(self):
        await self._db.commit()
        await self._db.execute("PRAGMA secure_delete = 0")


@pytest.mark.asyncio
async def test_every_batch_wipes_even_if_the_connection_lost_the_setting(db):
    for _ in range(3):
        await _row(db, "expired", timedelta(days=10))
    recorder = _SettingLostOnCommit(db)
    cutoff = (_NOW - timedelta(days=7)).isoformat()

    result = await dl_crud.prune_finished(recorder, created_before=cutoff, batch=1)

    assert result.deleted == 3
    assert recorder.secure_at_delete == [1, 1, 1, 1]


@pytest.mark.asyncio
async def test_deleted_text_is_gone_from_a_real_wal_database_file(tmp_path):
    """Against a file in WAL mode, as an install runs it, not the in-memory
    test database: after the prune and a checkpoint, the deleted rows' text
    is nowhere in the file. A control row deleted without the prune stays
    readable, which proves the byte search can see a survivor."""
    import aiosqlite

    from genesis.db.schema import create_all_tables

    path = tmp_path / "genesis.db"
    conn = await aiosqlite.connect(path)
    try:
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA secure_delete = 0")
        await create_all_tables(conn)
        markers = [f"PRUNE-MARKER-{uuid.uuid4().hex}" for _ in range(3)]
        for status, marker in zip(("expired", "replayed", "expired"), markers, strict=True):
            await dl_crud.create(
                conn,
                id=uuid.uuid4().hex,
                operation_type="chain_exhausted:site",
                payload=marker * 20,
                target_provider="all",
                failure_reason="exhausted",
                created_at=(_NOW - timedelta(days=10)).isoformat(),
                status=status,
            )
        control = f"CONTROL-MARKER-{uuid.uuid4().hex}"
        await conn.execute(
            "INSERT INTO dead_letter (id, operation_type, payload, target_provider, "
            "failure_reason, created_at, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("control", "x", control * 20, "all", "x", _NOW.isoformat(), "pending"),
        )
        await conn.commit()
        await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        result = await dl_crud.prune_finished(
            conn, created_before=(_NOW - timedelta(days=7)).isoformat()
        )
        await conn.execute("DELETE FROM dead_letter WHERE id = 'control'")  # secure_delete back to 0
        await conn.commit()
        await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        await conn.close()

    data = path.read_bytes()
    wal = path.with_name(path.name + "-wal")
    if wal.exists():
        data += wal.read_bytes()
    assert result.deleted == 3
    assert control.encode() in data  # the search sees text a plain delete leaves
    assert not [m for m in markers if m.encode() in data]


class _RestoreFails(_Recorder):
    """Fails the first DELETE, then fails the statement restoring the setting."""

    async def execute(self, sql, *args):
        if sql.startswith("PRAGMA secure_delete = ") and not sql.endswith("ON"):
            raise RuntimeError("connection closing")
        return await super().execute(sql, *args)


@pytest.mark.asyncio
async def test_a_failed_restore_never_hides_the_prune_error(db):
    await _row(db, "expired", timedelta(days=10))
    recorder = _RestoreFails(db, fail_delete=True)
    with pytest.raises(RuntimeError, match="disk I/O error"):
        await dl_crud.prune_finished(recorder, created_before=_NOW.isoformat())


def test_retention_covers_the_errors_view_widest_range():
    """The dashboard Errors view lists dead letters of any status over its
    chosen range; retention shorter than its widest range would empty part of
    that view."""
    import re
    from pathlib import Path

    import genesis
    from genesis.routing.dead_letter import FINISHED_RETENTION_DAYS

    template = (
        Path(genesis.__file__).resolve().parent / "dashboard" / "templates" / "genesis_errors.html"
    ).read_text(encoding="utf-8")
    ranges = re.search(r"const ranges = \{([^}]*)\}", template)
    assert ranges, "the Errors view's range table moved; update this test"
    hours = [int(h) for h in re.findall(r":\s*(\d+)", ranges.group(1))]
    assert hours and max(hours) <= FINISHED_RETENTION_DAYS * 24
