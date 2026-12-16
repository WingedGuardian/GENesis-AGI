"""Tests for SessionManager."""

import asyncio
import json
import logging
from pathlib import Path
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


# ── #3032: pending bookmark persistence is awaited, extraction is not ──


def _write_pending(pending, session_id, text):
    pending.write_text(
        json.dumps(
            {
                "session_id": session_id,
                "messages": [{"role": "user", "text": text}],
                "transcript_path": "",
            }
        )
    )


def _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path, session_id="sess-a", text="first"):
    pending = tmp_path / "pending_bookmark.json"
    monkeypatch.setattr(SessionManager, "_PENDING_BOOKMARK_FILE", pending)
    _write_pending(pending, session_id, text)

    class _FakeRT:
        memory_store = object()
        hybrid_retriever = object()

    monkeypatch.setattr("genesis.runtime.GenesisRuntime.instance", lambda: _FakeRT())
    return pending


def _install_fake_bookmark_manager(monkeypatch, persist, extract):
    """Fake BookmarkManager whose two phases run the given async callbacks."""

    class _FakeBookmarkManager:
        def __init__(self, **kwargs):
            pass

        async def persist_micro(self, *, cc_session_id, context_messages, transcript_path=""):
            return await persist(cc_session_id)

        async def run_micro_extraction(
            self, *, bookmark_id, cc_session_id, context_messages, transcript_path=""
        ):
            await extract(cc_session_id)

    monkeypatch.setattr("genesis.bookmark.manager.BookmarkManager", _FakeBookmarkManager)


async def _wait_until(predicate, attempts=100):
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not met within attempt budget")


async def test_get_or_create_foreground_does_not_await_pending_bookmark(
    db, manager, monkeypatch, tmp_path
):
    """Persistence completes before creation returns (so first-turn recall
    can find the bookmark); the blocked LLM extraction does not."""
    pending = _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path, "sess-prev", "hello")
    persisted, extracted = [], []
    release = asyncio.Event()

    async def persist(sid):
        persisted.append(sid)
        return f"bookmark-{sid}"

    async def extract(sid):
        extracted.append(sid)
        await release.wait()

    _install_fake_bookmark_manager(monkeypatch, persist, extract)

    sess = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    assert sess is not None
    assert sess["status"] == "active"
    assert persisted == ["sess-prev"]
    assert not pending.exists()
    assert not list(tmp_path.glob("pending_bookmark.json.claimed-*"))
    task = manager._pending_bookmark_task
    assert task is not None
    await _wait_until(lambda: extracted == ["sess-prev"])
    assert not task.done()  # extraction still blocked, creation already returned
    release.set()
    await task
    assert extracted == ["sess-prev"]


async def test_get_or_create_foreground_background_task_failure_logged(
    db, manager, monkeypatch, tmp_path, caplog
):
    """An exception escaping the deferred extraction is logged, not lost,
    and does not fail foreground creation."""
    _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path)

    async def persist(sid):
        return f"bookmark-{sid}"

    async def extract(sid):
        raise RuntimeError("boom")

    _install_fake_bookmark_manager(monkeypatch, persist, extract)
    with caplog.at_level(logging.ERROR):
        sess = await manager.get_or_create_foreground(
            user_id="u1",
            channel=ChannelType.TELEGRAM,
        )
        task = manager._pending_bookmark_task
        assert task is not None
        await task
    assert sess is not None
    assert "Failed to run deferred bookmark extraction" in caplog.text


async def test_get_or_create_foreground_processes_pending_bookmark_in_background(
    db, manager, monkeypatch, tmp_path
):
    """With a pending bookmark file present, the session is created after
    persistence only; the file is consumed and extraction runs in the
    background task tracked on the manager."""
    pending = _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path, "sess-prev", "hello")
    persisted, extracted = [], []

    async def persist(sid):
        persisted.append(sid)
        return "bookmark-1"

    async def extract(sid):
        extracted.append(sid)

    _install_fake_bookmark_manager(monkeypatch, persist, extract)

    sess = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    assert sess is not None
    assert persisted == ["sess-prev"]
    task = manager._pending_bookmark_task
    assert task is not None
    await task
    assert not pending.exists()
    assert not list(tmp_path.glob("pending_bookmark.json.claimed-*"))
    assert extracted == ["sess-prev"]


async def test_schedule_pending_bookmark_keeps_in_flight_task(db, manager, monkeypatch, tmp_path):
    """A second schedule while background persistence is still running must
    not overwrite ``_pending_bookmark_processing_task`` (dropping the strong
    reference to the in-flight task) nor start a concurrent duplicate."""
    pending = _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path)
    release = asyncio.Event()
    persisted, extracted = [], []

    async def persist(sid):
        persisted.append(sid)
        await release.wait()
        return f"bookmark-{sid}"

    async def extract(sid):
        extracted.append(sid)

    _install_fake_bookmark_manager(monkeypatch, persist, extract)

    manager._schedule_pending_bookmark()
    first = manager._pending_bookmark_processing_task
    assert first is not None
    manager._schedule_pending_bookmark()
    assert manager._pending_bookmark_processing_task is first
    await asyncio.sleep(0)  # let the first pass start and block
    assert persisted == ["sess-a"]
    release.set()
    await first
    await _wait_until(lambda: extracted == ["sess-a"])
    task = manager._pending_bookmark_task
    assert task is not None
    await task
    assert persisted == ["sess-a"]
    assert not pending.exists()


async def test_pending_bookmark_written_during_extraction_is_drained(
    db, manager, monkeypatch, tmp_path
):
    """A bookmark written by a second SessionEnd while the first bookmark's
    extraction is still running — and a foreground creation during that
    interval — must not be dropped: the creation persists B (claiming it
    by rename leaves A's claimed file untouched), and the busy extraction
    worker drains B's extraction when A's finishes (#5679 review)."""
    pending = _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path, "sess-a", "first")
    extraction_started = asyncio.Event()
    release = asyncio.Event()
    persisted, extracted = [], []

    async def persist(sid):
        persisted.append(sid)
        return f"bookmark-{sid}"

    async def extract(sid):
        extracted.append(sid)
        if len(extracted) == 1:
            extraction_started.set()
            await release.wait()

    _install_fake_bookmark_manager(monkeypatch, persist, extract)

    # First creation persists A and schedules its (blocked) extraction.
    await manager.get_or_create_foreground(user_id="u1", channel=ChannelType.TELEGRAM)
    first_task = manager._pending_bookmark_task
    assert first_task is not None
    await asyncio.wait_for(extraction_started.wait(), timeout=5)
    assert persisted == ["sess-a"]

    # Second SessionEnd writes B while A's extraction is in flight; a new
    # foreground creation persists B and queues its extraction behind A's.
    _write_pending(pending, "sess-b", "second")
    await manager.get_or_create_foreground(user_id="u2", channel=ChannelType.TELEGRAM)
    assert manager._pending_bookmark_task is first_task
    assert persisted == ["sess-a", "sess-b"]
    assert not pending.exists()

    release.set()
    await first_task
    await _wait_until(lambda: extracted == ["sess-a", "sess-b"])
    assert not pending.exists()
    assert not list(tmp_path.glob("pending_bookmark.json.claimed-*"))


async def test_pending_bookmark_written_during_extraction_drained_without_new_creation(
    db, manager, monkeypatch, tmp_path
):
    """A bookmark written by a second SessionEnd while the first bookmark's
    extraction is still running — with NO foreground creation in between —
    must still be drained when the in-flight task completes, or it sits
    until the next SessionEnd overwrites it (#5679 review).

    This is the case the previous existed-before flag got wrong: the pass
    started with A present, removed A, and B arrived during extraction, so
    at completion the stale flag said "file already accounted for" and B
    was skipped. Claiming by rename makes B's presence at the pending
    path unambiguous at completion.
    """
    pending = _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path, "sess-a", "first")
    extraction_started = asyncio.Event()
    release = asyncio.Event()
    persisted, extracted = [], []

    async def persist(sid):
        persisted.append(sid)
        return f"bookmark-{sid}"

    async def extract(sid):
        extracted.append(sid)
        if len(extracted) == 1:
            extraction_started.set()
            await release.wait()

    _install_fake_bookmark_manager(monkeypatch, persist, extract)

    # First creation persists A and schedules its (blocked) extraction.
    await manager.get_or_create_foreground(user_id="u1", channel=ChannelType.TELEGRAM)
    first_task = manager._pending_bookmark_task
    assert first_task is not None
    await asyncio.wait_for(extraction_started.wait(), timeout=5)
    assert persisted == ["sess-a"]

    # Second SessionEnd writes B during A's extraction; no new foreground
    # creation (hence no schedule call) follows.
    _write_pending(pending, "sess-b", "second")

    release.set()
    await first_task
    # Completion alone must drain B: persist it, then extract it.
    await _wait_until(lambda: extracted == ["sess-a", "sess-b"])
    assert persisted == ["sess-a", "sess-b"]
    assert not pending.exists()
    assert not list(tmp_path.glob("pending_bookmark.json.claimed-*"))


async def test_get_or_create_foreground_tolerates_pending_bookmark_filesystem_error(
    db, manager, monkeypatch, tmp_path
):
    """A PermissionError probing the handoff directory (Path.exists/glob
    propagate it on Python 3.12 when the directory is unsearchable) is
    logged and must not block foreground session creation."""
    pending = _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path)
    real_glob = Path.glob

    def denied_glob(self, pattern):
        if "claimed" in pattern:
            raise PermissionError("directory search denied")
        yield from real_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", denied_glob)

    sess = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    assert sess is not None
    assert sess["status"] == "active"
    assert manager._pending_bookmark_task is None
    assert pending.exists()  # untouched: nothing was claimed or consumed


async def test_claimed_bookmark_removal_failure_does_not_retry_immediately(
    db, manager, monkeypatch, tmp_path
):
    """If the claimed file cannot be removed after persistence, completion
    must not spin retrying it: the orphan is left for the next foreground
    creation, and no follow-up pass runs against it now."""
    pending = _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path)
    persisted, extracted = [], []

    async def persist(sid):
        persisted.append(sid)
        return f"bookmark-{sid}"

    async def extract(sid):
        extracted.append(sid)

    _install_fake_bookmark_manager(monkeypatch, persist, extract)

    real_unlink = Path.unlink
    failed_once = []

    def flaky_unlink(self, missing_ok=False):
        if ".claimed-" in self.name and not failed_once:
            failed_once.append(True)
            raise OSError("cannot remove claimed file")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)

    await manager.get_or_create_foreground(user_id="u1", channel=ChannelType.TELEGRAM)
    task = manager._pending_bookmark_task
    assert task is not None
    await task
    for _ in range(20):
        await asyncio.sleep(0)
    assert persisted == ["sess-a"]
    assert extracted == ["sess-a"]
    assert not pending.exists()
    orphans = list(tmp_path.glob("pending_bookmark.json.claimed-*"))
    assert len(orphans) == 1  # left recoverable, not spun on


async def test_persist_failure_leaves_claimed_handoff_recoverable(
    db, manager, monkeypatch, tmp_path
):
    """A persistence failure does not discard the handoff: the claimed
    file stays on disk (pending path already renamed away) for the next
    foreground creation to retry."""
    pending = _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path)

    async def persist(sid):
        raise RuntimeError("store unavailable")

    async def extract(sid):
        raise AssertionError("extraction must not run without persistence")

    _install_fake_bookmark_manager(monkeypatch, persist, extract)

    sess = await manager.get_or_create_foreground(
        user_id="u1",
        channel=ChannelType.TELEGRAM,
    )
    assert sess is not None  # failure logged, creation not blocked
    assert not pending.exists()
    orphans = list(tmp_path.glob("pending_bookmark.json.claimed-*"))
    assert len(orphans) == 1
    assert manager._pending_bookmark_task is None


async def test_aclose_cancels_extraction_without_starting_replacement_work(
    db, manager, monkeypatch, tmp_path
):
    """Shutdown during extraction: aclose() disables rescheduling before
    cancelling, so the completion callback starts no replacement task;
    the already-persisted bookmark is not lost and a handoff written
    during extraction stays pending for the next launch."""
    pending = _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path, "sess-a", "first")
    extraction_started = asyncio.Event()
    persisted, extracted = [], []

    async def persist(sid):
        persisted.append(sid)
        return f"bookmark-{sid}"

    async def extract(sid):
        extracted.append(sid)
        extraction_started.set()
        await asyncio.Event().wait()

    _install_fake_bookmark_manager(monkeypatch, persist, extract)

    await manager.get_or_create_foreground(user_id="u1", channel=ChannelType.TELEGRAM)
    first_task = manager._pending_bookmark_task
    assert first_task is not None
    await asyncio.wait_for(extraction_started.wait(), timeout=5)

    _write_pending(pending, "sess-b", "second")

    await manager.aclose()
    assert first_task.done()
    for _ in range(20):
        await asyncio.sleep(0)
    assert manager._pending_bookmark_task is first_task  # no replacement started
    assert manager._pending_bookmark_processing_task is None
    assert persisted == ["sess-a"]  # A was persisted before extraction began
    assert pending.exists()  # B untouched, recoverable next launch

    manager._schedule_pending_bookmark()  # closed: must stay a no-op
    assert manager._pending_bookmark_processing_task is None


async def test_aclose_during_persistence_leaves_claimed_handoff_recoverable(
    db, manager, monkeypatch, tmp_path
):
    """Exit while persistence is in its first store call: cancellation
    must not discard the handoff — the claimed file remains on disk for
    the next launch (the old read-then-unlink pass deleted it first)."""
    pending = _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path)
    persist_started = asyncio.Event()

    async def persist(sid):
        persist_started.set()
        await asyncio.Event().wait()
        return f"bookmark-{sid}"

    async def extract(sid):
        raise AssertionError("extraction must not run")

    _install_fake_bookmark_manager(monkeypatch, persist, extract)

    manager._schedule_pending_bookmark()
    processing = manager._pending_bookmark_processing_task
    assert processing is not None
    await asyncio.wait_for(persist_started.wait(), timeout=5)

    await manager.aclose()
    assert processing.done()
    assert not pending.exists()
    orphans = list(tmp_path.glob("pending_bookmark.json.claimed-*"))
    assert len(orphans) == 1
    assert json.loads(orphans[0].read_text())["session_id"] == "sess-a"


async def test_concurrent_persist_claims_handoff_once(db, manager, monkeypatch, tmp_path):
    """Two concurrent persist passes for one handoff must persist it once:
    the second waits on the persist lock instead of claiming the first
    pass's in-flight claimed file as an orphan and duplicating it."""
    _install_fake_pending_bookmark_runtime(monkeypatch, tmp_path)
    persisted = []
    release = asyncio.Event()

    async def persist(sid):
        persisted.append(sid)
        await release.wait()
        return f"bookmark-{sid}"

    async def extract(sid):
        pass

    _install_fake_bookmark_manager(monkeypatch, persist, extract)

    first = asyncio.create_task(manager.process_pending_bookmark())
    await _wait_until(lambda: persisted == ["sess-a"])
    second = asyncio.create_task(manager.process_pending_bookmark())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert persisted == ["sess-a"]  # second pass has not claimed/persisted yet
    release.set()
    results = await asyncio.gather(first, second)
    assert persisted == ["sess-a"]
    assert results[0] == "bookmark-sess-a"
    assert results[1] is None
    task = manager._pending_bookmark_task
    assert task is not None
    await task


@pytest.mark.asyncio
async def test_unremovable_claimed_handoff_a_does_not_starve_pending_handoff_b(
    db, tmp_path, monkeypatch
):
    """If unlinking claimed handoff A fails after persistence while handoff B
    is pending, A must not be re-claimed ahead of B and B must persist cleanly."""
    from unittest.mock import MagicMock, patch

    from genesis.cc.session_manager import SessionManager

    mgr = SessionManager(db=db)
    pending_file = tmp_path / "pending_bookmark.json"
    monkeypatch.setattr(mgr, "_PENDING_BOOKMARK_FILE", pending_file)

    persisted_sessions: list[str] = []
    extracted_sessions: list[str] = []
    extraction_done = asyncio.Event()
    b_written = False

    async def fake_persist_micro(self, *, cc_session_id, context_messages, transcript_path=""):
        persisted_sessions.append(cc_session_id)
        return f"bm-{cc_session_id}"

    async def fake_run_micro_extraction(
        self, *, bookmark_id, cc_session_id, context_messages, transcript_path=""
    ):
        nonlocal b_written
        extracted_sessions.append(cc_session_id)
        if cc_session_id == "sess-a" and not b_written:
            b_written = True
            pending_file.write_text(
                json.dumps(
                    {
                        "session_id": "sess-b",
                        "messages": [{"role": "user", "content": "handoff B"}],
                    }
                )
            )
        if len(extracted_sessions) >= 2:
            extraction_done.set()

    orig_unlink = Path.unlink
    failed_once = {"a": False}

    def flaky_unlink(self, *args, **kwargs):
        if ".claimed-" in self.name and not failed_once["a"]:
            failed_once["a"] = True
            raise OSError("simulated busy unlink for A")
        if ".claimed-" in self.name and self.name in mgr._pending_bookmark_unremovable:
            raise OSError("A still unremovable")
        return orig_unlink(self, *args, **kwargs)

    pending_file.write_text(
        json.dumps(
            {
                "session_id": "sess-a",
                "messages": [{"role": "user", "content": "handoff A"}],
            }
        )
    )

    fake_rt = MagicMock()
    fake_rt.memory_store = MagicMock()
    fake_rt.hybrid_retriever = MagicMock()

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    with (
        patch("genesis.runtime.GenesisRuntime.instance", return_value=fake_rt),
        patch("genesis.bookmark.manager.BookmarkManager.persist_micro", new=fake_persist_micro),
        patch(
            "genesis.bookmark.manager.BookmarkManager.run_micro_extraction",
            new=fake_run_micro_extraction,
        ),
    ):
        bm_id = await mgr.process_pending_bookmark()
        assert bm_id == "bm-sess-a"
        await asyncio.wait_for(extraction_done.wait(), timeout=5.0)
        await asyncio.sleep(0.05)
        await mgr.aclose()

    assert persisted_sessions == ["sess-a", "sess-b"]
    assert extracted_sessions == ["sess-a", "sess-b"]
    assert not pending_file.exists()


@pytest.mark.asyncio
async def test_runtime_shutdown_calls_session_manager_aclose_before_db_close():
    """GenesisRuntime.shutdown() must close SessionManager while the DB is still open."""
    from genesis.runtime._core import GenesisRuntime

    order: list[str] = []

    class _FakeSessionManager:
        async def aclose(self) -> None:
            order.append("session_manager.aclose")

    class _FakeDB:
        async def close(self) -> None:
            order.append("db.close")

    rt = GenesisRuntime()
    rt._bootstrapped = True
    rt._session_manager = _FakeSessionManager()  # type: ignore[assignment]
    rt._db = _FakeDB()  # type: ignore[assignment]

    await rt.shutdown()
    assert order == ["session_manager.aclose", "db.close"]
