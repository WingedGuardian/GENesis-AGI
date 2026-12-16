"""Tests for SessionManager."""

import json
from unittest.mock import AsyncMock

import pytest

from genesis.cc.session_manager import SessionManager
from genesis.cc.types import CCModel, ChannelType, EffortLevel, SessionType
from genesis.db.crud import cc_sessions


@pytest.fixture
def mock_invoker():
    return AsyncMock()


@pytest.fixture
async def manager(db, mock_invoker):
    return SessionManager(db=db, invoker=mock_invoker, day_boundary_hour=0)


async def test_create_foreground(db, manager):
    sess = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    assert sess is not None
    assert sess["session_type"] == "foreground"
    assert sess["status"] == "active"


async def test_get_existing_foreground(db, manager):
    s1 = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    s2 = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    assert s1["id"] == s2["id"]


async def test_get_or_create_flips_checkpointed_to_active(db, manager):
    """A reaped (checkpointed) foreground session is revived to 'active' on
    reuse, preserving its id so --resume continues (D3 resume safety)."""
    s1 = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    await cc_sessions.checkpoint_dark(db, s1["id"], checkpointed_at="2026-07-22T12:00:00+00:00")
    assert (await cc_sessions.get_by_id(db, s1["id"]))["status"] == "checkpointed"
    s2 = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    assert s2["id"] == s1["id"]
    assert s2["status"] == "active"
    assert (await cc_sessions.get_by_id(db, s1["id"]))["status"] == "active"


async def test_create_background(db, manager):
    sess = await manager.create_background(
        session_type=SessionType.BACKGROUND_REFLECTION,
        model=CCModel.SONNET,
        effort=EffortLevel.HIGH,
    )
    assert sess["session_type"] == "background_reflection"
    assert sess["model"] == "sonnet"


async def test_create_background_dispatch_mode(db, manager):
    """dispatch_mode is stored in metadata JSON alongside skill_tags."""
    sess = await manager.create_background(
        session_type=SessionType.BACKGROUND_REFLECTION,
        model=CCModel.SONNET,
        dispatch_mode="cli",
    )
    meta = json.loads(sess["metadata"])
    assert meta["dispatch_mode"] == "cli"


async def test_create_background_dispatch_mode_with_skill_tags(db, manager):
    """Both dispatch_mode and skill_tags coexist in metadata."""
    sess = await manager.create_background(
        session_type=SessionType.BACKGROUND_REFLECTION,
        model=CCModel.SONNET,
        skill_tags=["deep-reflection"],
        dispatch_mode="cli",
    )
    meta = json.loads(sess["metadata"])
    assert meta["dispatch_mode"] == "cli"
    assert meta["skill_tags"] == ["deep-reflection"]


async def test_create_background_no_dispatch_mode(db, manager):
    """Without dispatch_mode, metadata only contains skill_tags (backward compat)."""
    sess = await manager.create_background(
        session_type=SessionType.BACKGROUND_REFLECTION,
        model=CCModel.SONNET,
        skill_tags=["light-reflection"],
    )
    meta = json.loads(sess["metadata"])
    assert "dispatch_mode" not in meta
    assert meta["skill_tags"] == ["light-reflection"]


async def test_create_background_with_profile(db, manager):
    """Profile is stored in metadata at creation time."""
    sess = await manager.create_background(
        session_type=SessionType.BACKGROUND_TASK,
        model=CCModel.SONNET,
        dispatch_mode="direct",
        profile="observe",
    )
    meta = json.loads(sess["metadata"])
    assert meta["profile"] == "observe"
    assert meta["dispatch_mode"] == "direct"


async def test_create_background_no_profile(db, manager):
    """Without profile, metadata omits the key (backward compat)."""
    sess = await manager.create_background(
        session_type=SessionType.BACKGROUND_REFLECTION,
        model=CCModel.SONNET,
    )
    assert sess["metadata"] is None


async def test_checkpoint(db, manager):
    sess = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    await manager.checkpoint(sess["id"])
    row = await cc_sessions.get_by_id(db, sess["id"])
    assert row["status"] == "checkpointed"


async def test_complete(db, manager):
    sess = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    await manager.complete(sess["id"])
    row = await cc_sessions.get_by_id(db, sess["id"])
    assert row["status"] == "completed"


async def test_cleanup_stale(db, manager):
    """Per-type cleanup: expire stale light reflections but preserve foreground."""
    # Expirable: light reflection (stale)
    await cc_sessions.create(
        db,
        id="stale-bg",
        session_type="background_reflection",
        model="sonnet",
        effort="medium",
        status="active",
        user_id="u1",
        channel="bridge",
        started_at="2026-03-07T06:00:00",
        last_activity_at="2026-03-07T06:00:00",
        source_tag="reflection_light",
    )
    # Protected: foreground session (never auto-expired)
    await cc_sessions.create(
        db,
        id="stale-fg",
        session_type="foreground",
        model="sonnet",
        effort="medium",
        status="active",
        user_id="u1",
        channel="telegram",
        started_at="2026-03-07T06:00:00",
        last_activity_at="2026-03-07T06:00:00",
    )
    count = await manager.cleanup_stale(max_idle_minutes=60)
    assert count >= 1
    bg_row = await cc_sessions.get_by_id(db, "stale-bg")
    assert bg_row["status"] == "expired"
    fg_row = await cc_sessions.get_by_id(db, "stale-fg")
    assert fg_row["status"] == "active"  # Foreground never auto-expired


async def test_cleanup_stale_fires_end_hooks(db, manager):
    """T2-B: the reaper path must fire session end-hooks for swept rows —
    the old crud reap_stale bypassed SessionManager and never did."""
    await cc_sessions.create(
        db,
        id="stale-hook",
        session_type="background_task",
        model="sonnet",
        effort="medium",
        status="active",
        user_id="u1",
        channel="telegram",
        started_at="2026-03-07T06:00:00",
        last_activity_at="2026-03-07T06:00:00",
        source_tag="direct_session",
    )
    fired: list[str] = []

    async def _hook(session_id: str) -> None:
        fired.append(session_id)

    manager.add_on_end(_hook)
    count = await manager.cleanup_stale(max_idle_minutes=60)
    assert count == 1
    assert fired == ["stale-hook"]
    row = await cc_sessions.get_by_id(db, "stale-hook")
    assert row["status"] == "expired"


async def test_cleanup_stale_respects_cutoff(db, manager):
    """A recently-active background session is NOT swept (6h cron passes
    max_idle_minutes=360; recent activity must survive)."""
    from datetime import UTC, datetime

    now = datetime.now(UTC).isoformat()
    await cc_sessions.create(
        db,
        id="fresh-bg",
        session_type="background_task",
        model="sonnet",
        effort="medium",
        status="active",
        user_id="u1",
        channel="telegram",
        started_at=now,
        last_activity_at=now,
        source_tag="direct_session",
    )
    count = await manager.cleanup_stale(max_idle_minutes=360)
    assert count == 0
    row = await cc_sessions.get_by_id(db, "fresh-bg")
    assert row["status"] == "active"


async def test_create_background_stamps_origin(db, manager):
    sess = await manager.create_background(
        session_type=SessionType.BACKGROUND_TASK,
        model=CCModel.SONNET,
        origin="external_untrusted",
    )
    row = await cc_sessions.get_by_id(db, sess["id"])
    assert row["origin_class"] == "external_untrusted"


async def test_create_background_origin_defaults_null(db, manager):
    sess = await manager.create_background(
        session_type=SessionType.BACKGROUND_TASK,
        model=CCModel.SONNET,
    )
    row = await cc_sessions.get_by_id(db, sess["id"])
    assert row["origin_class"] is None


async def test_foreground_origin_stays_null(db, manager):
    sess = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    row = await cc_sessions.get_by_id(db, sess["id"])
    assert row["origin_class"] is None  # owner-supervised, read first_party


async def test_foreground_gateway_origin_external(db, manager):
    """WS-3 (Codex PR #1431 finding A): a gateway (web/OpenClaw) foreground
    session is stamped external_untrusted durably, so reflection_window_origin
    (which reads cc_sessions.origin_class) treats a reflection overlapping it as
    external and does not launder its user_model_delta to first_party."""
    sess = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.WEB,
    )
    row = await cc_sessions.get_by_id(db, sess["id"])
    assert row["origin_class"] == "external_untrusted"


async def test_check_morning_reset_uses_local_utc_boundary(db, manager, monkeypatch):
    """Boundary is LOCAL midnight, serialized in UTC so the query_stale string
    comparison against stored +00:00 timestamps stays lexicographically correct.
    """
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    import genesis.util.tz as tz_module

    # Fixed UTC-4 offset (Etc/GMT+4) — no real location, install-generic.
    monkeypatch.setattr(tz_module, "_USER_TZ", ZoneInfo("Etc/GMT+4"))

    # now = 2026-08-24 12:00 UTC (08:00 at UTC-4). Local midnight = 2026-08-24 04:00 UTC.
    now = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)

    # Background session last-active 02:00 UTC — before the local boundary → stale.
    await cc_sessions.create(
        db,
        id="stale-bg",
        session_type="background_task",
        model="sonnet",
        status="active",
        started_at="2026-08-24T02:00:00+00:00",
        last_activity_at="2026-08-24T02:00:00+00:00",
        source_tag="background",
    )
    assert await manager.check_morning_reset(user_id="u1", now=now) is True

    # After the stale one is retired, a session last-active 06:00 UTC (after the
    # local boundary) is not stale yet today.
    await cc_sessions.update_status(db, "stale-bg", status="completed")
    await cc_sessions.create(
        db,
        id="fresh-bg",
        session_type="background_task",
        model="sonnet",
        status="active",
        started_at="2026-08-24T06:00:00+00:00",
        last_activity_at="2026-08-24T06:00:00+00:00",
        source_tag="background",
    )
    assert await manager.check_morning_reset(user_id="u1", now=now) is False


async def test_new_session_does_not_wait_for_the_previous_sessions_bookmark(db, manager):
    """Bookmarking the previous session runs an LLM extraction (104 s once on a
    live install, after a provider fallback). The pending file is written by
    whichever session ended last, so a chat reply must not wait for it."""
    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_bookmark(*, include_pending):
        started.set()
        await release.wait()

    manager._drain_pending_bookmarks = slow_bookmark
    sess = await asyncio.wait_for(
        manager.get_or_create_foreground(user_id="u1", channel=ChannelType.TELEGRAM),
        timeout=5,
    )
    assert sess["status"] == "active"
    await asyncio.wait_for(started.wait(), timeout=5)  # still processed, in the background
    release.set()
    await asyncio.gather(*manager._background)
    assert manager._background == set()  # the finished task let go of its reference


def _pending_bookmark_env(tmp_path, monkeypatch, fake_create_micro):
    """Point the manager at a temp pending file and fake the bookmark backend."""
    import subprocess
    from types import SimpleNamespace

    pending = tmp_path / "pending_bookmark.json"
    pending.write_text(json.dumps(
        {"session_id": "prev-1", "messages": [{"text": "hi"}], "transcript_path": ""},
    ))
    monkeypatch.setattr(SessionManager, "_PENDING_BOOKMARK_FILE", pending)

    class FakeBookmarkManager:
        def __init__(self, **_kw):
            pass

        create_micro = staticmethod(fake_create_micro)

    monkeypatch.setattr("genesis.bookmark.manager.BookmarkManager", FakeBookmarkManager)
    runtime = SimpleNamespace(memory_store=object(), hybrid_retriever=object())
    monkeypatch.setattr("genesis.runtime.GenesisRuntime.instance", lambda: runtime)
    proc = subprocess.Popen(["true"])
    proc.wait()
    return pending, proc.pid  # a pid that has exited


async def test_an_interrupted_bookmark_is_saved_once_after_a_restart(manager, tmp_path, monkeypatch):
    """The pending request is released only once the bookmark is indexed, so a
    server stopped mid-bookmark leaves a claim the next start picks up."""
    import asyncio

    calls: list[str] = []

    async def create_micro(cc_session_id, context_messages, *, transcript_path="", on_indexed=None):
        calls.append(cc_session_id)
        if len(calls) == 1:
            raise asyncio.CancelledError  # the server stopped before the index write
        await on_indexed()
        return "bm-1"

    pending, dead_pid = _pending_bookmark_env(tmp_path, monkeypatch, create_micro)
    with pytest.raises(asyncio.CancelledError):
        await manager.process_pending_bookmark()
    claims = list(tmp_path.glob("pending_bookmark.json.claim-*"))
    assert not pending.exists() and len(claims) == 1  # claimed, not deleted

    # After a restart the claim's owner is gone.
    claims[0].rename(claims[0].with_name(f"pending_bookmark.json.claim-{dead_pid}-left"))
    assert await manager.process_pending_bookmark() == "bm-1"
    assert calls == ["prev-1", "prev-1"]
    assert list(tmp_path.glob("pending_bookmark.json*")) == []  # released after indexing


async def test_two_new_sessions_never_bookmark_the_same_request(manager, tmp_path, monkeypatch):
    import asyncio

    calls: list[str] = []
    gate = asyncio.Event()

    async def create_micro(cc_session_id, context_messages, *, transcript_path="", on_indexed=None):
        calls.append(cc_session_id)
        await gate.wait()
        await on_indexed()
        return "bm-1"

    _pending_bookmark_env(tmp_path, monkeypatch, create_micro)
    first = asyncio.create_task(manager.process_pending_bookmark())
    second = asyncio.create_task(manager.process_pending_bookmark())
    await asyncio.sleep(0.05)
    gate.set()
    results = await asyncio.gather(first, second)
    assert calls == ["prev-1"]
    assert set(results) == {"bm-1", None}


async def test_a_bookmark_whose_index_write_failed_is_dropped_not_rerun(manager, tmp_path, monkeypatch):
    """create_micro logs a failed index write and returns without calling
    on_indexed; the request is dropped rather than kept to re-run forever."""
    async def create_micro(cc_session_id, context_messages, *, transcript_path="", on_indexed=None):
        return "bm-unindexed"

    _pending_bookmark_env(tmp_path, monkeypatch, create_micro)
    assert await manager.process_pending_bookmark() is None
    assert list(tmp_path.glob("pending_bookmark.json*")) == []


def _write_left_claim(pending, dead_pid, session_id):
    claim = pending.with_name(f"pending_bookmark.json.claim-{dead_pid}-left")
    claim.write_text(json.dumps({"session_id": session_id, "messages": [{"text": "hi"}]}))
    return claim


async def test_a_new_session_bookmarks_a_left_claim_and_the_pending_request(
    manager, tmp_path, monkeypatch
):
    """A claim a stopped server left must not use up the pickup: the pending
    request beside it is bookmarked too, and first, because a later SessionEnd
    can overwrite it while the left claim waits safely."""
    import asyncio

    calls: list[str] = []

    async def create_micro(cc_session_id, context_messages, *, transcript_path="", on_indexed=None):
        calls.append(cc_session_id)
        await on_indexed()
        return f"bm-{cc_session_id}"

    pending, dead_pid = _pending_bookmark_env(tmp_path, monkeypatch, create_micro)
    _write_left_claim(pending, dead_pid, "left-1")
    await manager.get_or_create_foreground(user_id="u1", channel=ChannelType.TELEGRAM)
    await asyncio.gather(*manager._background)
    assert calls == ["prev-1", "left-1"]
    assert list(tmp_path.glob("pending_bookmark.json*")) == []


async def test_a_reused_session_recovers_a_left_claim_but_not_the_pending_file(
    manager, tmp_path, monkeypatch
):
    """After a restart a long-lived thread reuses its session, so the reuse path
    recovers a left claim. It leaves the pending file, which a SessionEnd may
    still be writing, to the next new session."""
    import asyncio

    calls: list[str] = []

    async def create_micro(cc_session_id, context_messages, *, transcript_path="", on_indexed=None):
        calls.append(cc_session_id)
        await on_indexed()
        return f"bm-{cc_session_id}"

    await manager.get_or_create_foreground(user_id="u1", channel=ChannelType.TELEGRAM)
    await asyncio.gather(*manager._background)
    pending, dead_pid = _pending_bookmark_env(tmp_path, monkeypatch, create_micro)
    _write_left_claim(pending, dead_pid, "left-1")
    await manager.get_or_create_foreground(user_id="u1", channel=ChannelType.TELEGRAM)
    await asyncio.gather(*manager._background)
    assert calls == ["left-1"]
    assert pending.exists()
