"""Tests for outreach_history CRUD."""

import sqlite3

import pytest

from genesis.db.crud import outreach

_COMMON = dict(
    signal_type="news",
    topic="AI updates",
    category="finding",
    salience_score=0.8,
    channel="discord",
    message_content="Check this out",
    created_at="2026-01-01T00:00:00",
)


async def test_create_and_get(db):
    rid = await outreach.create(db, id="oh1", **_COMMON)
    assert rid == "oh1"
    row = await outreach.get_by_id(db, "oh1")
    assert row is not None
    assert row["channel"] == "discord"


async def test_get_nonexistent(db):
    assert await outreach.get_by_id(db, "nope") is None


async def test_list_by_channel(db):
    await outreach.create(db, id="oh2", **_COMMON)
    await outreach.create(db, id="oh3", **{**_COMMON, "channel": "slack"})
    rows = await outreach.list_by_channel(db, "discord")
    assert all(r["channel"] == "discord" for r in rows)


async def test_list_by_channel_empty(db):
    rows = await outreach.list_by_channel(db, "nonexistent")
    assert rows == []


async def test_record_engagement(db):
    await outreach.create(db, id="oh4", **_COMMON)
    assert (
        await outreach.record_engagement(
            db,
            "oh4",
            engagement_outcome="useful",
            engagement_signal="user_reply",
            prediction_error=0.1,
        )
        is True
    )
    row = await outreach.get_by_id(db, "oh4")
    assert row["engagement_outcome"] == "useful"


async def test_record_engagement_nonexistent(db):
    assert await outreach.record_engagement(db, "nope", engagement_outcome="x") is False


async def test_record_delivery(db):
    await outreach.create(db, id="oh5", **_COMMON)
    assert await outreach.record_delivery(db, "oh5", delivered_at="2026-01-02") is True
    row = await outreach.get_by_id(db, "oh5")
    assert row["delivered_at"] == "2026-01-02"


async def test_record_delivery_nonexistent(db):
    assert await outreach.record_delivery(db, "nope", delivered_at="x") is False


async def test_delivered_topic_exists_true_only_after_delivery(db):
    # The UNWINDOWED delivered-already probe: a created-but-undelivered row must NOT
    # count (delivered_at IS NULL), and the same row must count once delivered.
    await outreach.create(db, id="oh_dt1", **{**_COMMON, "signal_type": "pt", "topic": "T1"})
    assert await outreach.delivered_topic_exists(db, signal_type="pt", topic="T1") is False
    await outreach.record_delivery(db, "oh_dt1", delivered_at="2026-01-02T00:00:00+00:00")
    assert await outreach.delivered_topic_exists(db, signal_type="pt", topic="T1") is True


async def test_delivered_topic_exists_is_exact_on_both_keys(db):
    # signal_type AND topic must both match — a near-miss on either is not this event.
    await outreach.create(db, id="oh_dt2", **{**_COMMON, "signal_type": "pt", "topic": "T2"})
    await outreach.record_delivery(db, "oh_dt2", delivered_at="2026-01-02T00:00:00+00:00")
    assert await outreach.delivered_topic_exists(db, signal_type="pt", topic="T2") is True
    assert await outreach.delivered_topic_exists(db, signal_type="other", topic="T2") is False
    assert await outreach.delivered_topic_exists(db, signal_type="pt", topic="T2 ") is False


async def test_delivered_topic_exists_ignores_the_dedup_window(db):
    # The point of this helper vs governance._is_duplicate: NO time window. A delivery
    # far outside any dedup window still reports True.
    await outreach.create(
        db,
        id="oh_dt3",
        **{**_COMMON, "signal_type": "pt", "topic": "T3", "created_at": "2020-01-01T00:00:00"},
    )
    await outreach.record_delivery(db, "oh_dt3", delivered_at="2020-01-01T00:00:00+00:00")
    assert await outreach.delivered_topic_exists(db, signal_type="pt", topic="T3") is True


async def test_create_with_delivered_at_commits_timestamp_with_the_row(db):
    # Issue #4144: the success path writes row + delivered_at in ONE insert, so
    # the committed row is immediately visible to delivered_topic_exists. There
    # is no intermediate committed state with a delivery_id but no timestamp.
    await outreach.create(
        db,
        id="oh_atomic",
        delivered_at="2020-01-01T00:00:00+00:00",
        delivery_id="msg-1",
        **{**_COMMON, "signal_type": "pt", "topic": "T-atomic"},
    )
    row = await outreach.get_by_id(db, "oh_atomic")
    assert row["delivered_at"] == "2020-01-01T00:00:00+00:00"
    assert await outreach.delivered_topic_exists(db, signal_type="pt", topic="T-atomic") is True


async def test_plain_create_without_delivered_at_stays_undelivered(db):
    # Regression control for the old two-commit stop point (issue #4144): a
    # plain create is the first commit of the old create-then-record_delivery
    # pair. Stopping there leaves a row a delivery_id cannot rescue --
    # delivered_topic_exists deliberately requires delivered_at, and old
    # ambiguous rows must not be inferred as delivered. Pending/failed
    # records keep this NULL semantics by omitting delivered_at.
    await outreach.create(
        db,
        id="oh_pending",
        delivery_id="msg-2",
        **{**_COMMON, "signal_type": "pt", "topic": "T-pending"},
    )
    row = await outreach.get_by_id(db, "oh_pending")
    assert row["delivered_at"] is None
    assert await outreach.delivered_topic_exists(db, signal_type="pt", topic="T-pending") is False


async def test_delete(db):
    await outreach.create(db, id="oh6", **_COMMON)
    assert await outreach.delete(db, "oh6") is True


async def test_delete_nonexistent(db):
    assert await outreach.delete(db, "nope") is False


async def test_duplicate_id_raises(db):
    await outreach.create(db, id="ohdup", **_COMMON)
    with pytest.raises(sqlite3.IntegrityError):
        await outreach.create(db, id="ohdup", **_COMMON)


# ─── person_id tests ─────────────────────────────────────────────────────────


async def test_person_id_defaults_to_none(db):
    await outreach.create(db, id="ohpid1", **_COMMON)
    row = await outreach.get_by_id(db, "ohpid1")
    assert row["person_id"] is None


async def test_create_with_person_id(db):
    await outreach.create(db, id="ohpid2", person_id="user-42", **_COMMON)
    row = await outreach.get_by_id(db, "ohpid2")
    assert row["person_id"] == "user-42"


async def test_list_by_channel_filters_by_person_id(db):
    await outreach.create(db, id="ohpid3", person_id="alice", **_COMMON)
    await outreach.create(db, id="ohpid4", person_id="bob", **_COMMON)
    rows = await outreach.list_by_channel(db, "discord", person_id="alice")
    assert len(rows) == 1
    assert rows[0]["id"] == "ohpid3"


# --- sync reader (hook context) ---------------------------------------------


def _seed_notifications(path):
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE outreach_history "
        "(id TEXT PRIMARY KEY, topic TEXT, category TEXT, delivered_at TEXT)"
    )
    conn.executemany(
        "INSERT INTO outreach_history (id, topic, category, delivered_at) VALUES (?,?,?,?)",
        [
            ("a", "PR steward: #1 closed", "notification", "2026-07-20T00:00:00+00:00"),
            ("b", "Billy update", "notification", "2026-07-20T00:00:00+00:00"),  # topic
            ("c", "PR steward tick", "digest", "2026-07-20T00:00:00+00:00"),  # category
            ("d", "PR steward: #2", "notification", None),  # null delivered_at
        ],
    )
    conn.commit()
    conn.close()


def test_get_notifications_by_topic_sync_filters(tmp_path):
    db = tmp_path / "g.db"
    _seed_notifications(db)
    rows = outreach.get_notifications_by_topic_sync(str(db), topic_like="%steward%")
    assert [r["id"] for r in rows] == ["a"]  # topic+category+non-null delivered_at


def test_get_notifications_by_topic_sync_missing_db_returns_empty(tmp_path):
    assert (
        outreach.get_notifications_by_topic_sync(str(tmp_path / "nope.db"), topic_like="%x%") == []
    )
