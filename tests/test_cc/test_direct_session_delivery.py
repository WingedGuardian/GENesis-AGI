"""Tests for the background-session delivery model.

Covers DeliveryMode derivation, origin-target resolution, the framework
delivery helper (_deliver_result_to_origin), and the _run_session wiring that
routes a RESULT-mode outcome (success AND failure) back to its origin thread.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.cc.direct_session import (
    DirectSessionRequest,
    DirectSessionResult,
    DirectSessionRunner,
)
from genesis.cc.types import CCOutput, DeliveryMode, StreamEvent
from genesis.db.crud import cc_sessions

# ---------------------------------------------------------------------------
# DeliveryMode derivation — legacy callers must be behaviorally unchanged
# ---------------------------------------------------------------------------


class TestDeliveryModeDerivation:
    def test_from_legacy_maps_bools(self):
        assert DeliveryMode.from_legacy(False, False) is DeliveryMode.SILENT
        assert DeliveryMode.from_legacy(True, False) is DeliveryMode.FAILURE_ONLY
        # notify_on_failure_only is a no-op today; both notify=True combos collapse.
        assert DeliveryMode.from_legacy(True, True) is DeliveryMode.FAILURE_ONLY

    def test_request_derives_mode_from_notify(self):
        assert DirectSessionRequest(prompt="x", notify=True).delivery_mode is (
            DeliveryMode.FAILURE_ONLY
        )
        assert DirectSessionRequest(prompt="x", notify=False).delivery_mode is (DeliveryMode.SILENT)

    def test_explicit_result_mode_preserved(self):
        r = DirectSessionRequest(
            prompt="x",
            delivery_mode=DeliveryMode.RESULT,
            origin_session_id="sess-abc",
        )
        assert r.delivery_mode is DeliveryMode.RESULT
        assert r.origin_session_id == "sess-abc"


# ---------------------------------------------------------------------------
# Origin-target resolution (pure static method)
# ---------------------------------------------------------------------------


class TestResolveOriginTarget:
    f = staticmethod(DirectSessionRunner._resolve_origin_target)

    # --- Preferred path: persisted chat_id (all new sessions) ---
    def test_dm_uses_persisted_chat_id(self):
        assert self.f("telegram", "12345678", "tg-12345678", None, "-100999") == (
            "12345678",
            None,
        )

    def test_group_uses_persisted_chat_id(self):
        # A group chat (chat.id != user.id, no thread) delivers to the GROUP, not
        # the user's DM — the exact misroute the persisted chat_id closes.
        assert self.f("telegram", "-100555", "tg-12345678", None, "-100999") == (
            "-100555",
            None,
        )

    def test_forum_uses_persisted_chat_id_and_thread(self):
        assert self.f("telegram", "-100999", "tg-12345678", "110", "-100999") == (
            "-100999",
            110,
        )

    def test_non_telegram_unaddressable(self):
        assert self.f("terminal", "999", "tg-1", None, "-100999") == (None, None)
        assert self.f(None, "999", "tg-1", None, "-100999") == (None, None)

    def test_bad_thread_id_unaddressable(self):
        assert self.f("telegram", "999", "tg-1", "not-an-int", "-100999") == (None, None)

    # --- Legacy fallback: chat_id absent (rows predating capture) ---
    def test_legacy_dm_reconstructs_from_user_id(self):
        assert self.f("telegram", None, "tg-12345678", None, "-100999") == ("12345678", None)

    def test_legacy_forum_uses_forum_chat_id(self):
        assert self.f("telegram", None, "tg-1", "110", "-100999") == ("-100999", 110)

    def test_legacy_forum_without_chat_unaddressable(self):
        assert self.f("telegram", None, "tg-1", "110", None) == (None, None)

    def test_legacy_non_numeric_user_unaddressable(self):
        assert self.f("telegram", None, "tg-notanumber", None, "-100999") == (None, None)


# ---------------------------------------------------------------------------
# _deliver_result_to_origin — framework delivery helper
# ---------------------------------------------------------------------------


def _runner_with_pipeline(db):
    """A runner whose runtime exposes a capturing outreach pipeline + the db."""
    pipeline = MagicMock()
    pipeline.submit_urgent = AsyncMock(return_value=None)
    pipeline._forum_chat_id = "-1002000"
    rt = MagicMock()
    rt._outreach_pipeline = pipeline
    rt._db = db
    runner = DirectSessionRunner(
        invoker=AsyncMock(),
        session_manager=AsyncMock(),
        config_builder=AsyncMock(),
        runtime=rt,
    )
    return runner, pipeline


async def _make_origin(db, *, session_id, channel, user_id, thread_id=None, chat_id=None):
    await cc_sessions.create(
        db,
        id=session_id,
        session_type="foreground",
        model="opus",
        started_at="2026-07-22T00:00:00+00:00",
        last_activity_at="2026-07-22T00:00:00+00:00",
        user_id=user_id,
        channel=channel,
        thread_id=thread_id,
        chat_id=chat_id,
    )


class TestDeliverResultToOrigin:
    async def test_dm_delivery(self, db):
        await _make_origin(db, session_id="o-dm", channel="telegram", user_id="tg-12345678")
        runner, pipeline = _runner_with_pipeline(db)
        req = DirectSessionRequest(
            prompt="x", delivery_mode=DeliveryMode.RESULT, origin_session_id="o-dm"
        )
        res = DirectSessionResult(session_id="s1", success=True, output_text="the findings")
        await runner._deliver_result_to_origin(req, res)

        pipeline.submit_urgent.assert_awaited_once()
        sent = pipeline.submit_urgent.call_args.args[0]
        assert sent.target_chat_id == "12345678"
        assert sent.target_thread_id is None
        assert sent.channel == "telegram"
        assert sent.verbatim is True
        assert "the findings" in sent.context
        assert sent.topic == "bg_result:s1"

    async def test_forum_delivery(self, db):
        await _make_origin(
            db, session_id="o-fx", channel="telegram", user_id="tg-1", thread_id="110"
        )
        runner, pipeline = _runner_with_pipeline(db)
        req = DirectSessionRequest(
            prompt="x", delivery_mode=DeliveryMode.RESULT, origin_session_id="o-fx"
        )
        res = DirectSessionResult(session_id="s2", success=True, output_text="report")
        await runner._deliver_result_to_origin(req, res)

        sent = pipeline.submit_urgent.call_args.args[0]
        assert sent.target_chat_id == "-1002000"  # the forum supergroup
        assert sent.target_thread_id == 110

    async def test_group_chat_delivery_uses_persisted_chat_id(self, db):
        # A group-chat origin (chat.id != user.id, no thread) must deliver to the
        # GROUP, not the requesting user's DM. Regression guard for the Codex P2.
        await _make_origin(
            db,
            session_id="o-grp",
            channel="telegram",
            user_id="tg-12345678",
            chat_id="-100555",
        )
        runner, pipeline = _runner_with_pipeline(db)
        req = DirectSessionRequest(
            prompt="x", delivery_mode=DeliveryMode.RESULT, origin_session_id="o-grp"
        )
        res = DirectSessionResult(session_id="sg", success=True, output_text="group report")
        await runner._deliver_result_to_origin(req, res)

        sent = pipeline.submit_urgent.call_args.args[0]
        assert sent.target_chat_id == "-100555"  # the group, NOT tg-12345678's DM
        assert sent.target_thread_id is None

    async def test_failure_delivered_to_origin(self, db):
        await _make_origin(db, session_id="o-f", channel="telegram", user_id="tg-1")
        runner, pipeline = _runner_with_pipeline(db)
        req = DirectSessionRequest(
            prompt="x", delivery_mode=DeliveryMode.RESULT, origin_session_id="o-f"
        )
        res = DirectSessionResult(session_id="s3", success=False, error="boom")
        await runner._deliver_result_to_origin(req, res)

        sent = pipeline.submit_urgent.call_args.args[0]
        assert "boom" in sent.context
        assert "✗" in sent.context

    async def test_timeout_failure_notice_carries_partial_tail_and_paths(self, db):
        # #3045: the delivered failure notice used to carry only the error
        # string. It now carries a short tail of the partial output plus the
        # paths to the full partial file and the transcript.
        await _make_origin(db, session_id="o-part", channel="telegram", user_id="tg-1")
        runner, pipeline = _runner_with_pipeline(db)
        req = DirectSessionRequest(
            prompt="x", delivery_mode=DeliveryMode.RESULT, origin_session_id="o-part"
        )
        res = DirectSessionResult(
            session_id="s-part",
            success=False,
            error="CCTimeoutError: Timeout after 3600s (partial: 2014 chars)",
            output_text="A" * 2000 + "final findings tail",
            partial=True,
            partial_output_path="/home/<user>/.genesis/output/bg-session-s-part-partial.md",
            transcript_path="/home/<user>/.claude/projects/-x/cc-part.jsonl",
        )
        await runner._deliver_result_to_origin(req, res)

        sent = pipeline.submit_urgent.call_args.args[0]
        assert "CCTimeoutError" in sent.context
        assert "final findings tail" in sent.context
        assert "A" * 900 not in sent.context  # tail only, not the whole
        assert "bg-session-s-part-partial.md" in sent.context
        assert "cc-part.jsonl" in sent.context

    async def test_timeout_failure_notice_carries_transcript_without_partial_text(self, db):
        # A timeout during thinking or tool use emits no assistant text, so
        # output_text is empty even though the transcript path (from the
        # session id captured early) is known. The failure notice must still
        # carry the transcript pointer, not only the error -- and must not
        # invent a partial-output tail that does not exist.
        await _make_origin(db, session_id="o-empty-part", channel="telegram", user_id="tg-1")
        runner, pipeline = _runner_with_pipeline(db)
        req = DirectSessionRequest(
            prompt="x", delivery_mode=DeliveryMode.RESULT, origin_session_id="o-empty-part"
        )
        res = DirectSessionResult(
            session_id="s-empty-part",
            success=False,
            error="CCTimeoutError: Timeout after 3600s",
            output_text="",
            transcript_path="/home/<user>/.claude/projects/-x/cc-empty-part.jsonl",
        )
        await runner._deliver_result_to_origin(req, res)

        sent = pipeline.submit_urgent.call_args.args[0]
        assert "CCTimeoutError" in sent.context
        assert "cc-empty-part.jsonl" in sent.context
        assert "Partial output before it stopped" not in sent.context

    async def test_oversized_output_writes_file_and_pointers(self, db, tmp_path, monkeypatch):
        # Redirect the artifact dir to a temp path.
        import genesis.cc.direct_session as ds

        monkeypatch.setattr(ds.Path, "home", lambda: tmp_path)
        await _make_origin(db, session_id="o-big", channel="telegram", user_id="tg-1")
        runner, pipeline = _runner_with_pipeline(db)
        big = "A" * 9000
        req = DirectSessionRequest(
            prompt="x", delivery_mode=DeliveryMode.RESULT, origin_session_id="o-big"
        )
        res = DirectSessionResult(session_id="s4", success=True, output_text=big)
        await runner._deliver_result_to_origin(req, res)

        sent = pipeline.submit_urgent.call_args.args[0]
        assert len(sent.context) < 9000  # truncated for delivery
        assert "truncated" in sent.context
        artifact = tmp_path / ".genesis" / "output" / "bg-session-s4.md"
        assert artifact.exists()
        assert artifact.read_text() == big  # full raw content saved

    async def test_unaddressable_origin_falls_back_not_dropped(self, db):
        # A non-telegram origin can't be targeted → deliver to the default surface.
        await _make_origin(db, session_id="o-term", channel="terminal", user_id="tg-1")
        runner, pipeline = _runner_with_pipeline(db)
        req = DirectSessionRequest(
            prompt="x", delivery_mode=DeliveryMode.RESULT, origin_session_id="o-term"
        )
        res = DirectSessionResult(session_id="s5", success=True, output_text="done")
        await runner._deliver_result_to_origin(req, res)

        pipeline.submit_urgent.assert_awaited_once()
        sent = pipeline.submit_urgent.call_args.args[0]
        assert sent.target_chat_id is None
        assert sent.channel is None  # default channel selection
        assert "could not be addressed" in sent.context

    async def test_no_origin_id_skips_without_error(self, db):
        runner, pipeline = _runner_with_pipeline(db)
        req = DirectSessionRequest(prompt="x", delivery_mode=DeliveryMode.RESULT)
        res = DirectSessionResult(session_id="s6", success=True, output_text="x")
        await runner._deliver_result_to_origin(req, res)
        pipeline.submit_urgent.assert_not_awaited()


# ---------------------------------------------------------------------------
# _run_session wiring — RESULT routes both terminal states to origin delivery
# ---------------------------------------------------------------------------


def _cc_output(*, is_error=False, text="hi"):
    return CCOutput(
        session_id="cc-1",
        text=text,
        model_used="sonnet",
        cost_usd=0.0,
        input_tokens=1,
        output_tokens=1,
        duration_ms=10,
        exit_code=0,
        is_error=is_error,
    )


class TestRunSessionDeliveryWiring:
    async def test_success_result_mode_delivers(self):
        runner = DirectSessionRunner(
            invoker=AsyncMock(),
            session_manager=AsyncMock(),
            config_builder=AsyncMock(),
            runtime=MagicMock(),
        )
        runner._build_invocation = MagicMock(return_value=MagicMock(claude_code_tmpdir=None))
        runner._invoker.run_streaming = AsyncMock(return_value=_cc_output())
        runner._store_result = AsyncMock()
        runner._record_proposal_outcome = AsyncMock()
        runner._session_manager.complete = AsyncMock()
        runner._deliver_result_to_origin = AsyncMock()

        req = DirectSessionRequest(
            prompt="x", delivery_mode=DeliveryMode.RESULT, origin_session_id="o1"
        )
        await runner._run_session(req, "sess-1")
        runner._deliver_result_to_origin.assert_awaited_once()

    async def test_failure_result_mode_delivers_not_broadcast(self):
        runner = DirectSessionRunner(
            invoker=AsyncMock(),
            session_manager=AsyncMock(),
            config_builder=AsyncMock(),
            runtime=MagicMock(),
        )
        runner._build_invocation = MagicMock(return_value=MagicMock(claude_code_tmpdir=None))
        runner._invoker.run_streaming = AsyncMock(side_effect=RuntimeError("kaboom"))
        runner._store_result = AsyncMock()
        runner._record_proposal_outcome = AsyncMock()
        runner._session_manager.fail = AsyncMock()
        runner._deliver_result_to_origin = AsyncMock()
        runner._notify = AsyncMock()

        req = DirectSessionRequest(
            prompt="x", delivery_mode=DeliveryMode.RESULT, origin_session_id="o1"
        )
        with pytest.raises(RuntimeError):
            await runner._run_session(req, "sess-2")
        runner._deliver_result_to_origin.assert_awaited_once()
        runner._notify.assert_not_awaited()  # RESULT replaces the broadcast alert

    async def test_failure_legacy_mode_broadcasts_not_origin(self):
        runner = DirectSessionRunner(
            invoker=AsyncMock(),
            session_manager=AsyncMock(),
            config_builder=AsyncMock(),
            runtime=MagicMock(),
        )
        runner._build_invocation = MagicMock(return_value=MagicMock(claude_code_tmpdir=None))
        runner._invoker.run_streaming = AsyncMock(side_effect=RuntimeError("kaboom"))
        runner._store_result = AsyncMock()
        runner._record_proposal_outcome = AsyncMock()
        runner._session_manager.fail = AsyncMock()
        runner._deliver_result_to_origin = AsyncMock()
        runner._notify = AsyncMock(return_value="sent")
        runner._mark_paged = AsyncMock()

        # Owner-requested legacy caller (notify=True → FAILURE_ONLY): broadcast,
        # not origin.
        req = DirectSessionRequest(prompt="x", notify=True, caller_context="mcp_tool")
        with pytest.raises(RuntimeError):
            await runner._run_session(req, "sess-3")
        runner._notify.assert_awaited_once()
        # The broadcast's own result decides whether the stop counts as paged.
        runner._mark_paged.assert_awaited_once_with("sess-3", "sent")
        runner._deliver_result_to_origin.assert_not_awaited()

        # Any other caller's failure waits for the hourly stopped-session page.
        runner._notify.reset_mock()
        req = DirectSessionRequest(
            prompt="x", notify=True, source_tag="models_md_synthesis",
            caller_context="schedule:models_md_synthesis",
        )
        with pytest.raises(RuntimeError):
            await runner._run_session(req, "sess-4")
        runner._notify.assert_not_awaited()


class TestPartialRunsAreDeliveredAsStops:
    """A delivered RESULT is stamped paged, so the hourly stop page skips it:
    a partial run must therefore read as a stop in the message itself."""

    async def _send(self, db, sid, res):
        await _make_origin(db, session_id=f"o-{sid}", channel="telegram", user_id="tg-1")
        runner, pipeline = _runner_with_pipeline(db)
        req = DirectSessionRequest(
            prompt="x", delivery_mode=DeliveryMode.RESULT, origin_session_id=f"o-{sid}"
        )
        await runner._deliver_result_to_origin(req, res)
        return pipeline.submit_urgent.call_args.args[0].context

    async def test_missing_result_is_disclosed(self, db):
        res = DirectSessionResult(session_id="p1", success=True, output_text="half", partial=True)
        text = await self._send(db, "p1", res)
        assert "Background task stopped early" in text
        assert "ended before sending its final result" in text
        assert "✓" not in text

    async def test_truncated_run_carries_one_notice(self, db):
        from genesis.cc.direct_session import _BG_TRUNCATION_NOTICE

        res = DirectSessionResult(
            session_id="p2", success=True, output_text="half" + _BG_TRUNCATION_NOTICE, partial=True
        )
        text = await self._send(db, "p2", res)
        assert "Background task stopped early" in text
        assert "reached its time budget" in text
        assert "ended before sending its final result" not in text

    async def test_clean_finish_is_unchanged(self, db):
        res = DirectSessionResult(session_id="p3", success=True, output_text="done")
        text = await self._send(db, "p3", res)
        assert "✓ Background task complete" in text
        assert "stopped early" not in text


# ---------------------------------------------------------------------------
# Timeout failure preserves partial output, usage and transcript (#3045)
# ---------------------------------------------------------------------------


class TestTimeoutErrorEvidence:
    def test_defaults_are_empty(self):
        from genesis.cc.exceptions import CCTimeoutError

        exc = CCTimeoutError("Timeout after 5s")
        assert exc.partial_text == ""
        assert exc.cc_session_id is None
        assert (exc.input_tokens, exc.output_tokens, exc.cost_usd) == (0, 0, 0.0)

    def test_replay_unsafe_wrapper_inherits_evidence(self):
        from genesis.cc.exceptions import CCReplayUnsafeError, CCTimeoutError

        cause = CCTimeoutError(
            "t", partial_text="half", cc_session_id="cc-1", input_tokens=3, output_tokens=4,
        )
        wrapped = CCReplayUnsafeError("wrap", cause=cause)
        assert wrapped.partial_text == "half"
        assert wrapped.cc_session_id == "cc-1"
        assert (wrapped.input_tokens, wrapped.output_tokens) == (3, 4)


def _runner_with_real_session_manager(db, invoker):
    from types import SimpleNamespace

    from genesis.cc.session_manager import SessionManager

    sm = SessionManager(db=db, invoker=invoker, day_boundary_hour=0)
    runner = DirectSessionRunner(
        invoker=invoker,
        session_manager=sm,
        config_builder=AsyncMock(),
        runtime=SimpleNamespace(_db=db),
    )
    return runner, sm


async def _background_session(sm):
    from genesis.cc.types import CCModel, EffortLevel, SessionType

    session = await sm.create_background(
        session_type=SessionType.BACKGROUND_TASK,
        model=CCModel.SONNET,
        effort=EffortLevel.MEDIUM,
    )
    return session["id"]


class TestTimeoutFailurePreservesPartial:
    async def test_timeout_records_partial_usage_and_transcript(self, db, tmp_path, monkeypatch):
        import genesis.cc.direct_session as ds
        from genesis.cc.exceptions import CCTimeoutError
        from genesis.cc.types import CCInvocation

        monkeypatch.setattr(ds.Path, "home", lambda: tmp_path)
        invoker = AsyncMock()
        invoker.run_streaming = AsyncMock(
            side_effect=CCTimeoutError(
                "Timeout after 3600s (partial: 22 chars)",
                partial_text="partial findings tail",
                cc_session_id="cc-timeout-9",
                input_tokens=42000,
                output_tokens=9000,
                cost_usd=1.25,
                model_used="claude-sonnet-4-5",
            )
        )
        runner, sm = _runner_with_real_session_manager(db, invoker)
        runner._build_invocation = lambda _req, _sid: CCInvocation(prompt="x")
        sid = await _background_session(sm)

        with pytest.raises(CCTimeoutError):
            await runner._run_session(DirectSessionRequest(prompt="t"), sid)

        row = await cc_sessions.get_by_id(db, sid)
        assert row["status"] == "failed"
        assert row["input_tokens"] == 42000
        assert row["output_tokens"] == 9000
        assert row["cost_usd"] == 1.25
        meta = json.loads(row["metadata"])
        assert meta["output_text"] == "partial findings tail"
        assert meta["cc_session_id"] == "cc-timeout-9"
        assert meta["transcript_path"].endswith("cc-timeout-9.jsonl")
        assert meta["partial_output_path"].endswith("-partial.md")
        assert Path(meta["partial_output_path"]).read_text() == "partial findings tail"

    async def test_cc_identity_recorded_as_soon_as_known(self, db, tmp_path, monkeypatch):
        # The init event names the CC session long before the run ends; that
        # identity (and its transcript path) must survive a later failure
        # whose error never learned it (#3045).
        import genesis.cc.direct_session as ds
        from genesis.cc.types import CCInvocation

        monkeypatch.setattr(ds.Path, "home", lambda: tmp_path)
        invoker = AsyncMock()

        async def fake_run(invocation, on_event=None):
            await on_event(StreamEvent(event_type="init", session_id="cc-early-1"))
            raise RuntimeError("kaboom")

        invoker.run_streaming = fake_run
        runner, sm = _runner_with_real_session_manager(db, invoker)
        runner._build_invocation = lambda _req, _sid: CCInvocation(prompt="x")
        sid = await _background_session(sm)

        with pytest.raises(RuntimeError):
            await runner._run_session(DirectSessionRequest(prompt="t"), sid)

        row = await cc_sessions.get_by_id(db, sid)
        meta = json.loads(row["metadata"])
        assert meta["cc_session_id"] == "cc-early-1"
        assert meta["transcript_path"].endswith("cc-early-1.jsonl")
