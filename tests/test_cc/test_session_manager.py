"""Tests for SessionManager."""

import asyncio
import json
import logging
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


# ── #3032: pending bookmark processing runs in the background ──────────


async def test_get_or_create_foreground_does_not_await_pending_bookmark(db, manager, monkeypatch):
    """The session is created without waiting for the (blocked) bookmark
    extraction task; the task is tracked on the manager."""
    release = asyncio.Event()

    async def blocked_process_pending_bookmark():
        await release.wait()

    monkeypatch.setattr(manager, "process_pending_bookmark", blocked_process_pending_bookmark)

    sess = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    assert sess is not None
    assert sess["status"] == "active"
    task = manager._pending_bookmark_task
    assert task is not None
    assert not task.done()
    release.set()
    await task


async def test_get_or_create_foreground_background_task_failure_logged(
    db, manager, monkeypatch, caplog
):
    """An exception escaping process_pending_bookmark is logged by the
    background task's done callback, not lost."""

    async def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(manager, "process_pending_bookmark", boom)
    with caplog.at_level(logging.ERROR):
        sess = await manager.get_or_create_foreground(
            user_id="u1",
            channel=ChannelType.TELEGRAM,
        )
    assert sess is not None
    task = manager._pending_bookmark_task
    assert task is not None
    with pytest.raises(RuntimeError, match="boom"):
        await task
    assert "Background task 'genesis-pending-bookmark' failed" in caplog.text


async def test_get_or_create_foreground_processes_pending_bookmark_in_background(
    db, manager, monkeypatch, tmp_path
):
    """With a pending bookmark file present, the session is still created
    without waiting for the bookmark; the file is consumed and the
    bookmark is created by the background task."""
    pending = tmp_path / "pending_bookmark.json"
    monkeypatch.setattr(SessionManager, "_PENDING_BOOKMARK_FILE", pending)
    pending.write_text(
        json.dumps(
            {
                "session_id": "sess-prev",
                "messages": [{"role": "user", "text": "hello"}],
                "transcript_path": "",
            }
        )
    )

    class _FakeRT:
        memory_store = object()
        hybrid_retriever = object()

    monkeypatch.setattr("genesis.runtime.GenesisRuntime.instance", lambda: _FakeRT())

    created = []

    class _FakeBookmarkManager:
        def __init__(self, **kwargs):
            pass

        async def create_micro(self, *, cc_session_id, context_messages, transcript_path=""):
            created.append((cc_session_id, context_messages))
            return "bookmark-1"

    monkeypatch.setattr("genesis.bookmark.manager.BookmarkManager", _FakeBookmarkManager)

    sess = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    assert sess is not None
    task = manager._pending_bookmark_task
    assert task is not None
    await task
    assert not pending.exists()
    assert created
    assert created[0][0] == "sess-prev"


async def test_schedule_pending_bookmark_keeps_in_flight_task(db, manager, monkeypatch, tmp_path):
    """A second schedule while the bookmark task is still running must not
    overwrite ``_pending_bookmark_task`` (dropping the strong reference to
    the in-flight task) nor start a concurrent duplicate — but the trigger is
    preserved and runs one follow-up pass once the in-flight task completes
    (#5679 review)."""
    # The mocked pass never consumes a file, so point the drain-on-completion
    # file check at a path that stays absent for the whole test.
    monkeypatch.setattr(SessionManager, "_PENDING_BOOKMARK_FILE", tmp_path / "pending_bookmark.json")
    release = asyncio.Event()
    calls = 0

    async def blocked():
        nonlocal calls
        calls += 1
        await release.wait()

    monkeypatch.setattr(manager, "process_pending_bookmark", blocked)

    manager._schedule_pending_bookmark()
    first = manager._pending_bookmark_task
    assert first is not None
    manager._schedule_pending_bookmark()
    assert manager._pending_bookmark_task is first
    await asyncio.sleep(0)  # let the first pass start and block
    assert calls == 1
    release.set()
    await first
    # The preserved trigger starts a follow-up pass on completion.
    follow_up = first
    for _ in range(20):
        await asyncio.sleep(0)
        follow_up = manager._pending_bookmark_task
        if follow_up is not first:
            break
    assert follow_up is not first
    assert follow_up is not None
    await follow_up
    assert calls == 2
    assert not manager._pending_bookmark_retry


async def test_pending_bookmark_written_during_extraction_is_drained(
    db, manager, monkeypatch, tmp_path
):
    """A bookmark written by a second SessionEnd while the first bookmark's
    extraction is still running — and a foreground creation during that
    interval whose schedule call lands on the in-flight task — must not be
    dropped: when the in-flight task completes, the preserved trigger runs a
    follow-up pass that processes the second bookmark (#5679 review)."""
    pending = tmp_path / "pending_bookmark.json"
    monkeypatch.setattr(SessionManager, "_PENDING_BOOKMARK_FILE", pending)
    pending.write_text(
        json.dumps(
            {
                "session_id": "sess-a",
                "messages": [{"role": "user", "text": "first"}],
                "transcript_path": "",
            }
        )
    )

    class _FakeRT:
        memory_store = object()
        hybrid_retriever = object()

    monkeypatch.setattr("genesis.runtime.GenesisRuntime.instance", lambda: _FakeRT())

    extraction_started = asyncio.Event()
    release = asyncio.Event()
    created = []

    class _FakeBookmarkManager:
        def __init__(self, **kwargs):
            pass

        async def create_micro(self, *, cc_session_id, context_messages, transcript_path=""):
            created.append(cc_session_id)
            if len(created) == 1:
                extraction_started.set()
                await release.wait()
            return f"bookmark-{cc_session_id}"

    monkeypatch.setattr("genesis.bookmark.manager.BookmarkManager", _FakeBookmarkManager)

    # First creation schedules extraction of bookmark A, which blocks.
    await manager.get_or_create_foreground(user_id="u1", channel=ChannelType.TELEGRAM)
    first_task = manager._pending_bookmark_task
    assert first_task is not None
    await asyncio.wait_for(extraction_started.wait(), timeout=5)

    # Second SessionEnd writes bookmark B while A's extraction is in flight;
    # a new foreground creation during that interval finds the task busy.
    pending.write_text(
        json.dumps(
            {
                "session_id": "sess-b",
                "messages": [{"role": "user", "text": "second"}],
                "transcript_path": "",
            }
        )
    )
    await manager.get_or_create_foreground(user_id="u2", channel=ChannelType.TELEGRAM)
    assert manager._pending_bookmark_task is first_task

    release.set()
    await first_task
    # The follow-up pass (if the trigger was preserved) drains bookmark B.
    for _ in range(20):
        await asyncio.sleep(0)
        follow_up = manager._pending_bookmark_task
        if follow_up is not first_task and follow_up is not None:
            await follow_up
            break
    assert created == ["sess-a", "sess-b"]
    assert not pending.exists()


async def test_pending_bookmark_written_during_extraction_drained_without_new_creation(
    db, manager, monkeypatch, tmp_path
):
    """A bookmark written by a second SessionEnd while the first bookmark's
    extraction is still running — with NO foreground creation in between to
    preserve as a retry trigger — must still be drained when the in-flight
    task completes, or it sits until the next SessionEnd overwrites it
    (#5679 review, drain-on-completion half)."""
    pending = tmp_path / "pending_bookmark.json"
    monkeypatch.setattr(SessionManager, "_PENDING_BOOKMARK_FILE", pending)
    pending.write_text(
        json.dumps(
            {
                "session_id": "sess-a",
                "messages": [{"role": "user", "text": "first"}],
                "transcript_path": "",
            }
        )
    )

    class _FakeRT:
        memory_store = object()
        hybrid_retriever = object()

    monkeypatch.setattr("genesis.runtime.GenesisRuntime.instance", lambda: _FakeRT())

    extraction_started = asyncio.Event()
    release = asyncio.Event()
    created = []

    class _FakeBookmarkManager:
        def __init__(self, **kwargs):
            pass

        async def create_micro(self, *, cc_session_id, context_messages, transcript_path=""):
            created.append(cc_session_id)
            if len(created) == 1:
                extraction_started.set()
                await release.wait()
            return f"bookmark-{cc_session_id}"

    monkeypatch.setattr("genesis.bookmark.manager.BookmarkManager", _FakeBookmarkManager)

    # First creation schedules extraction of bookmark A, which blocks.
    await manager.get_or_create_foreground(user_id="u1", channel=ChannelType.TELEGRAM)
    first_task = manager._pending_bookmark_task
    assert first_task is not None
    await asyncio.wait_for(extraction_started.wait(), timeout=5)

    # Second SessionEnd writes bookmark B during A's extraction; no new
    # foreground creation (hence no schedule call) follows.
    pending.write_text(
        json.dumps(
            {
                "session_id": "sess-b",
                "messages": [{"role": "user", "text": "second"}],
                "transcript_path": "",
            }
        )
    )
    assert not manager._pending_bookmark_retry

    release.set()
    await first_task
    # Completion alone must drain B: a follow-up pass runs with no trigger.
    for _ in range(20):
        await asyncio.sleep(0)
        follow_up = manager._pending_bookmark_task
        if follow_up is not first_task and follow_up is not None:
            await follow_up
            break
    assert created == ["sess-a", "sess-b"]
    assert not pending.exists()
