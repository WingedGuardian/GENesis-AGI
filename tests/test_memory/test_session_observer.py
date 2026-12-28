"""Tests for the session observer hook and processor."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.memory.session_observer import (
    _find_observation_files,
    _format_observations_for_prompt,
    _infer_wing_from_files,
    _parse_notes,
    _read_lines,
    _recover_stale_processing_files,
    _restore_processing_files,
    process_pending_observations,
)

# ── Hook script tests (pure functions from the hook) ───────────────────


class TestHookExtraction:
    """Test the hook's key info extraction logic."""

    def test_extract_key_info_read(self):
        """Import and test _extract_key_info from the hook script."""
        import importlib.util

        hook_path = Path(__file__).parents[2] / "scripts" / "hooks" / "session_observer_hook.py"
        spec = importlib.util.spec_from_file_location("session_observer_hook", hook_path)
        hook_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook_mod)

        info = hook_mod._extract_key_info("Read", {"file_path": "${HOME}/genesis/src/foo.py"})
        assert info["file_path"] == "${HOME}/genesis/src/foo.py"

    def test_extract_key_info_bash(self):
        import importlib.util

        hook_path = Path(__file__).parents[2] / "scripts" / "hooks" / "session_observer_hook.py"
        spec = importlib.util.spec_from_file_location("session_observer_hook", hook_path)
        hook_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook_mod)

        info = hook_mod._extract_key_info("Bash", {"command": "git status"})
        assert info["command"] == "git status"

    def test_extract_key_info_grep(self):
        import importlib.util

        hook_path = Path(__file__).parents[2] / "scripts" / "hooks" / "session_observer_hook.py"
        spec = importlib.util.spec_from_file_location("session_observer_hook", hook_path)
        hook_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook_mod)

        info = hook_mod._extract_key_info("Grep", {"pattern": "def foo", "path": "/src"})
        assert info["pattern"] == "def foo"
        assert info["path"] == "/src"

    def test_truncate_output_short(self):
        import importlib.util

        hook_path = Path(__file__).parents[2] / "scripts" / "hooks" / "session_observer_hook.py"
        spec = importlib.util.spec_from_file_location("session_observer_hook", hook_path)
        hook_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook_mod)

        assert hook_mod._truncate_output("short") == "short"

    def test_truncate_output_long(self):
        import importlib.util

        hook_path = Path(__file__).parents[2] / "scripts" / "hooks" / "session_observer_hook.py"
        spec = importlib.util.spec_from_file_location("session_observer_hook", hook_path)
        hook_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook_mod)

        long_output = "x" * 5000
        result = hook_mod._truncate_output(long_output)
        assert len(result) < 2200
        assert "truncated" in result


# ── Processor tests ────────────────────────────────────────────────────


class TestParseNotes:
    def test_parse_valid_json(self):
        response = """```json
{
  "notes": [
    {
      "title": "Fixed memory recall filtering",
      "type": "bugfix",
      "narrative": "Wing/room filter was broken.",
      "files": ["src/genesis/mcp/memory/core.py"],
      "concepts": ["memory", "filtering"]
    }
  ]
}
```"""
        notes = _parse_notes(response)
        assert len(notes) == 1
        assert notes[0].title == "Fixed memory recall filtering"
        assert notes[0].note_type == "bugfix"
        assert "core.py" in notes[0].files[0]

    def test_parse_empty_notes(self):
        notes = _parse_notes('```json\n{"notes": []}\n```')
        assert notes == []

    def test_parse_invalid_json(self):
        with pytest.raises(ValueError):
            _parse_notes("not json at all")

    def test_a_reply_without_a_notes_list_is_an_error_not_an_empty_answer(self):
        for reply in ('No notes to report.', '{"notes": null}', '{"notes": "none"}',
                      '{"title": "t", "type": "bugfix"}', '"just a string"'):
            with pytest.raises(ValueError):
                _parse_notes(reply)

    def test_a_note_with_null_lists_is_read(self):
        notes = _parse_notes('{"notes": [{"title": "t", "files": null, "concepts": "x"}]}')
        assert notes[0].files == [] and notes[0].concepts == []

    def test_a_non_empty_notes_list_with_no_usable_note_is_an_error(self):
        # Skipping every item would settle the batch as sent and drop it.
        response = '```json\n{"notes": [{"type": "bugfix"}]}\n```'
        with pytest.raises(ValueError):
            _parse_notes(response)


class TestInferWing:
    def test_memory_wing(self):
        assert _infer_wing_from_files(["src/genesis/memory/store.py"]) == "memory"

    def test_infrastructure_wing(self):
        assert _infer_wing_from_files(["src/genesis/runtime/_core.py"]) == "infrastructure"

    def test_learning_wing(self):
        assert _infer_wing_from_files(["src/genesis/learning/triage.py"]) == "learning"

    def test_infrastructure_hooks(self):
        assert _infer_wing_from_files(["scripts/hooks/session_observer_hook.py"]) == "infrastructure"

    def test_infrastructure_config(self):
        assert _infer_wing_from_files(["${HOME}/genesis/config/model_routing.yaml"]) == "infrastructure"

    def test_no_match(self):
        assert _infer_wing_from_files(["README.md"]) is None

    def test_empty_files(self):
        assert _infer_wing_from_files([]) is None


class TestFormatObservations:
    def test_format_basic(self):
        obs = [
            {"tool_name": "Read", "key_info": {"file_path": "/foo/bar.py"}, "output_summary": "contents"},
            {"tool_name": "Bash", "key_info": {"command": "git status"}, "output_summary": ""},
        ]
        text = _format_observations_for_prompt(obs)
        assert "[Read]" in text
        assert "[Bash]" in text
        assert "file_path=/foo/bar.py" in text


class TestReadLines:
    def test_reads_every_non_empty_line_as_written(self, tmp_path):
        obs_file = tmp_path / "test.jsonl"
        lines = [json.dumps({"tool_name": f"Tool{i}", "ts": float(i)}) for i in range(20)]
        obs_file.write_text("\n".join(lines) + "\n\n")
        assert _read_lines(obs_file) == lines  # no cap: nothing is cut off

    def test_unreadable_file_reads_as_none(self, tmp_path):
        assert _read_lines(tmp_path / "gone.jsonl") is None  # left alone, never settled as empty


class TestFindObservationFiles:
    def test_finds_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "genesis.memory.session_observer._sessions_dir",
            lambda: tmp_path,
        )
        session_dir = tmp_path / "abc123"
        session_dir.mkdir()
        obs_file = session_dir / "tool_observations.jsonl"
        obs_file.write_text('{"tool_name": "Read"}\n')

        files = _find_observation_files()
        assert len(files) == 1
        assert files[0] == obs_file

    def test_skips_empty_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "genesis.memory.session_observer._sessions_dir",
            lambda: tmp_path,
        )
        session_dir = tmp_path / "abc123"
        session_dir.mkdir()
        obs_file = session_dir / "tool_observations.jsonl"
        obs_file.write_text("")

        files = _find_observation_files()
        assert len(files) == 0


@pytest.mark.asyncio
async def test_process_pending_observations_no_files(tmp_path, monkeypatch):
    """No observation files → immediate return with zero counts."""
    # Isolate BOTH filesystem touchpoints: _find_observation_files AND the
    # stale-recovery scan (_sessions_dir) — otherwise this unit test globs
    # (and could rename) files under the real ~/.genesis/sessions.
    monkeypatch.setattr(
        "genesis.memory.session_observer._sessions_dir",
        lambda: tmp_path,
    )
    monkeypatch.setattr(
        "genesis.memory.session_observer._find_observation_files",
        lambda: [],
    )
    store = AsyncMock()
    router = AsyncMock()
    result = await process_pending_observations(store=store, router=router)
    assert result.files_processed == 0
    assert result.observations_read == 0
    router.route_call.assert_not_called()


@pytest.mark.asyncio
async def test_process_pending_offloads_walkers(tmp_path, monkeypatch):
    """MW-0 A2: both synchronous filesystem walks (stale-recovery + file scan)
    run OFF the event loop via asyncio.to_thread, in order."""
    import genesis.memory.session_observer as so

    monkeypatch.setattr(so, "_sessions_dir", lambda: tmp_path)
    recover = MagicMock()
    find = MagicMock(return_value=[])
    monkeypatch.setattr(so, "_recover_stale_processing_files", recover)
    monkeypatch.setattr(so, "_find_observation_files", find)

    dispatched = []
    real_to_thread = so.asyncio.to_thread

    async def spy(fn, *a, **k):
        dispatched.append(fn)
        return await real_to_thread(fn, *a, **k)

    monkeypatch.setattr(so.asyncio, "to_thread", spy)

    result = await process_pending_observations(store=AsyncMock(), router=AsyncMock())
    assert result.files_processed == 0  # no files → early return
    # Both walks were dispatched through to_thread, recovery before the scan.
    assert dispatched == [recover, find]
    recover.assert_called_once()
    find.assert_called_once()


@pytest.mark.asyncio
async def test_process_pending_observations_stores_notes(tmp_path, monkeypatch):
    """Observations are read, LLM is called, notes are stored."""
    # Keep the stale-recovery scan off the real ~/.genesis/sessions
    monkeypatch.setattr(
        "genesis.memory.session_observer._sessions_dir",
        lambda: tmp_path,
    )
    # Setup observation file in a realistic directory structure
    session_dir = tmp_path / "test-session"
    session_dir.mkdir()
    obs_file = session_dir / "tool_observations.jsonl"
    obs_file.write_text(
        json.dumps({"tool_name": "Read", "key_info": {"file_path": "/foo.py"}, "output_summary": "code", "ts": 1.0}) + "\n"
        + json.dumps({"tool_name": "Edit", "key_info": {"file_path": "/foo.py"}, "output_summary": "done", "ts": 2.0}) + "\n"
    )

    monkeypatch.setattr(
        "genesis.memory.session_observer._find_observation_files",
        lambda: [obs_file],
    )

    # Mock router to return a valid extraction
    llm_response = MagicMock()
    llm_response.success = True
    llm_response.content = json.dumps({
        "notes": [{
            "title": "Read and edited foo.py",
            "type": "feature",
            "narrative": "Read foo.py and made edits.",
            "files": ["/foo.py"],
            "concepts": ["editing"],
        }],
    })

    router = AsyncMock()
    router.route_call.return_value = llm_response

    store = AsyncMock()
    store.store.return_value = "mem-123"

    result = await process_pending_observations(store=store, router=router)

    assert result.observations_read == 2
    assert result.notes_extracted == 1
    assert result.notes_stored == 1
    assert result.llm_calls == 1
    router.route_call.assert_called_once()
    store.store.assert_called_once()

    # Check store was called with correct params
    call_kwargs = store.store.call_args
    assert "session_note" in call_kwargs.kwargs["tags"]
    assert call_kwargs.kwargs["source_pipeline"] == "session_observer"
    assert call_kwargs.kwargs["source"] == "session_observer"

    # Verify atomic rename: original file should be gone (renamed to .processing
    # then deleted after processing)
    assert not obs_file.exists()
    assert not obs_file.with_suffix(".jsonl.processing").exists()
# ── restore path ────────────────────────────────────────────────────────


class TestRestoreProcessingFiles:
    """Leftover .processing files must return to their EXACT original path.

    Regression guard for the with_suffix bug: Path.with_suffix replaces only
    the LAST suffix, so deriving the original from the processing path turned
    tool_observations.jsonl.processing into tool_observations.jsonl.jsonl —
    a name the finder never scans, orphaning every restored file forever
    (108 orphans found on disk, 2026-07-13).
    """

    def test_restores_to_exact_original_name(self, tmp_path):
        original = tmp_path / "tool_observations.jsonl"
        processing = tmp_path / "tool_observations.jsonl.processing"
        processing.write_text('{"tool": "Read"}\n')

        _restore_processing_files([(original, processing)])

        assert original.exists()
        assert original.read_text() == '{"tool": "Read"}\n'
        assert not processing.exists()
        assert not (tmp_path / "tool_observations.jsonl.jsonl").exists()

    def test_appends_when_hook_recreated_original(self, tmp_path):
        original = tmp_path / "tool_observations.jsonl"
        original.write_text('{"tool": "Write"}\n')  # hook wrote while we processed
        processing = tmp_path / "tool_observations.jsonl.processing"
        processing.write_text('{"tool": "Read"}\n')

        _restore_processing_files([(original, processing)])

        assert original.read_text() == '{"tool": "Write"}\n{"tool": "Read"}\n'
        assert not processing.exists()
        assert not (tmp_path / "tool_observations.jsonl.jsonl").exists()

    def test_already_consumed_processing_is_noop(self, tmp_path):
        original = tmp_path / "tool_observations.jsonl"
        processing = tmp_path / "tool_observations.jsonl.processing"

        _restore_processing_files([(original, processing)])  # neither exists

        assert not original.exists()
        assert not processing.exists()
class TestRecoverStaleProcessingFiles:
    """Crash-stranded .processing files must be adopted back at tick start.

    The restore in process_pending_observations only covers files renamed by
    the CURRENT run — a server crash/restart mid-tick leaves a .processing
    file no future tick would ever scan (found live: one stranded since
    2026-05-13). Recovery: at tick start, restore any .processing older than
    STALE_PROCESSING_AGE_S; a live tick never holds one that long (45s
    budget, single-flight).
    """

    def test_stale_processing_is_recovered(self, tmp_path, monkeypatch):
        import genesis.memory.session_observer as mod

        monkeypatch.setattr(mod, "_sessions_dir", lambda: tmp_path)
        session_dir = tmp_path / "sid-1"
        session_dir.mkdir()
        stale = session_dir / "tool_observations.jsonl.processing"
        stale.write_text('{"tool": "Read"}\n')
        import os as _os

        old = stale.stat().st_mtime - (mod.STALE_PROCESSING_AGE_S + 60)
        _os.utime(stale, (old, old))

        _recover_stale_processing_files()

        original = session_dir / "tool_observations.jsonl"
        assert original.exists()
        assert original.read_text() == '{"tool": "Read"}\n'
        assert not stale.exists()

    def test_fresh_processing_is_left_alone(self, tmp_path, monkeypatch):
        import genesis.memory.session_observer as mod

        monkeypatch.setattr(mod, "_sessions_dir", lambda: tmp_path)
        session_dir = tmp_path / "sid-1"
        session_dir.mkdir()
        fresh = session_dir / "tool_observations.jsonl.processing"
        fresh.write_text('{"tool": "Read"}\n')  # mtime = now (a live tick)

        _recover_stale_processing_files()

        assert fresh.exists()
        assert not (session_dir / "tool_observations.jsonl").exists()

    @pytest.mark.asyncio
    async def test_rename_stamps_processing_start(self, tmp_path, monkeypatch):
        """Renamed .processing files carry a fresh mtime, not the source's.

        os.rename preserves st_mtime, so an hour-old backlog file would look
        "stale" to _recover_stale_processing_files the instant it's renamed —
        a recovery pass could then adopt a file mid-processing. Stamping at
        rename makes the guard measure time-since-rename (Codex P2, PR #1044).
        """
        import os as _os
        import time as _time

        import genesis.memory.session_observer as mod

        monkeypatch.setattr(mod, "_sessions_dir", lambda: tmp_path)
        session_dir = tmp_path / "sid-1"
        session_dir.mkdir()
        obs_file = session_dir / "tool_observations.jsonl"
        obs_file.write_text('{"tool": "Read"}\n')
        old = obs_file.stat().st_mtime - (mod.STALE_PROCESSING_AGE_S + 60)
        _os.utime(obs_file, (old, old))

        monkeypatch.setattr(mod, "_find_observation_files", lambda: [obs_file])

        captured = {}

        def capture_read(path):
            captured["mtime"] = path.stat().st_mtime
            return []

        monkeypatch.setattr(mod, "_read_lines", capture_read)

        await process_pending_observations(store=AsyncMock(), router=AsyncMock())

        assert "mtime" in captured
        assert _time.time() - captured["mtime"] < mod.STALE_PROCESSING_AGE_S

    def test_stale_processing_merges_into_recreated_original(self, tmp_path, monkeypatch):
        import genesis.memory.session_observer as mod

        monkeypatch.setattr(mod, "_sessions_dir", lambda: tmp_path)
        session_dir = tmp_path / "sid-1"
        session_dir.mkdir()
        original = session_dir / "tool_observations.jsonl"
        original.write_text('{"tool": "Write"}\n')  # hook wrote since the crash
        stale = session_dir / "tool_observations.jsonl.processing"
        stale.write_text('{"tool": "Read"}\n')
        import os as _os

        old = stale.stat().st_mtime - (mod.STALE_PROCESSING_AGE_S + 60)
        _os.utime(stale, (old, old))

        _recover_stale_processing_files()

        assert original.read_text() == '{"tool": "Write"}\n{"tool": "Read"}\n'
        assert not stale.exists()



# ── read position: nothing read is discarded (owner plan rev 3, 2026-12-09) ──


def _obs(i: int, session: str = "sid-a") -> str:
    return json.dumps(
        {"tool_name": "Read", "key_info": {"file_path": f"/f{i}.py"}, "ts": float(i),
         "session_id": session}
    )


def _session_file(root: Path, sid: str, n: int, start: int = 0) -> Path:
    d = root / sid
    d.mkdir()
    f = d / "tool_observations.jsonl"
    f.write_text("\n".join(_obs(start + i, sid) for i in range(n)) + "\n")
    return f


def _router(*, success=True, notes=1):
    response = MagicMock()
    response.success = success
    response.error = None if success else "provider down"
    response.content = json.dumps({"notes": [
        {"title": f"note {k}", "type": "discovery", "narrative": "n", "files": [], "concepts": []}
        for k in range(notes)
    ]})
    router = AsyncMock()
    router.route_call.return_value = response
    return router


def _kept(active: Path) -> list[str]:
    """The lines a session still has waiting: its backlog file beside the hook's."""
    from genesis.memory.session_observer import BACKLOG_NAME

    backlog = active.with_name(BACKLOG_NAME)
    return backlog.read_text().splitlines() if backlog.exists() else []


@pytest.fixture
def sessions_root(tmp_path, monkeypatch):
    import genesis.memory.session_observer as mod

    monkeypatch.setattr(mod, "_sessions_dir", lambda: tmp_path)
    monkeypatch.setattr(mod, "_FAILED_RUNS", {}, raising=False)
    return tmp_path


@pytest.mark.asyncio
async def test_lines_past_the_tick_budget_are_kept_not_deleted(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 70)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    # time cannot end this run, so only the 50 cap can stop it at 50 sent
    monkeypatch.setattr(mod, "MAX_PROCESSING_TIME_S", 3600.0)
    monkeypatch.setattr(mod, "MAX_OBS_PER_TICK", 50)

    result = await process_pending_observations(store=AsyncMock(), router=_router())

    # Counts, not wall-clock: the 50 cap is what ends the tick, and a loop that
    # ignored it would report 70 sent. Elapsed time on a slow runner says nothing.
    assert result.observations_read == 70
    assert result.observations_sent == 50
    assert result.observations_kept == 20
    # the 20 unsent lines are back where the hook writes, in order
    assert _kept(f) == [_obs(i) for i in range(50, 70)]


@pytest.mark.asyncio
async def test_time_budget_keeps_what_was_not_sent(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 30)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    monkeypatch.setattr(mod, "MAX_PROCESSING_TIME_S", -1.0)  # out of time at once

    result = await process_pending_observations(store=AsyncMock(), router=_router())

    assert result.observations_sent == 0
    assert _kept(f) == [_obs(i) for i in range(30)]


@pytest.mark.asyncio
async def test_a_failed_model_call_keeps_its_batch(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 20)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])

    result = await process_pending_observations(
        store=AsyncMock(), router=_router(success=False)
    )

    assert result.observations_sent == 0 and result.errors == 1
    assert len(_kept(f)) == 20


@pytest.mark.asyncio
async def test_one_model_call_never_mixes_sessions(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    a = _session_file(sessions_root, "sid-a", 4)
    b = _session_file(sessions_root, "sid-b", 4, start=100)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [a, b])
    router = _router(notes=1)
    store = AsyncMock()

    await process_pending_observations(store=store, router=router)

    assert router.route_call.await_count == 2
    for call in router.route_call.await_args_list:
        prompt = call.kwargs["messages"][0]["content"]
        assert ("/f0.py" in prompt) != ("/f100.py" in prompt)
    sids = [c.kwargs["source_session_id"] for c in store.store.await_args_list]
    assert sorted(sids) == ["sid-a", "sid-b"]


@pytest.mark.asyncio
async def test_notes_carry_session_and_inference_provenance(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 2)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    store = AsyncMock()

    await process_pending_observations(store=store, router=_router())

    kw = store.store.await_args.kwargs
    assert kw["source_session_id"] == "sid-a"
    assert kw["assertion_provenance"] == "self_inference"
    assert kw["memory_class"] == "fact"


@pytest.mark.asyncio
async def test_oldest_session_goes_first(sessions_root, monkeypatch):
    import os

    import genesis.memory.session_observer as mod

    new = _session_file(sessions_root, "sid-new", 50)
    old = _session_file(sessions_root, "sid-old", 50, start=500)
    os.utime(old, (1_000_000, 1_000_000))
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [new, old])
    monkeypatch.setattr(mod, "MAX_OBS_PER_TICK", 50)
    store = AsyncMock()

    await process_pending_observations(store=store, router=_router())

    # only 50 fit in a tick: the older session gets them, the newer one waits intact
    assert {c.kwargs["source_session_id"] for c in store.store.await_args_list} == {"sid-old"}
    assert len(_kept(new)) == 50


def test_session_id_falls_back_to_the_directory(tmp_path):
    from genesis.memory.session_observer import _session_id

    path = tmp_path / "sid-dir" / "tool_observations.jsonl.processing"
    assert _session_id(path, ['{"tool_name": "Read"}']) == "sid-dir"



@pytest.mark.asyncio
async def test_a_session_whose_batch_keeps_failing_does_not_block_others(
    sessions_root, monkeypatch
):
    import os

    import genesis.memory.session_observer as mod

    bad = _session_file(sessions_root, "sid-bad", 5)
    good = _session_file(sessions_root, "sid-good", 5, start=100)
    os.utime(bad, (1_000_000, 1_000_000))  # oldest: it leads every run
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [bad, good])

    ok = MagicMock(success=True, error=None, content=json.dumps({"notes": []}))
    down = MagicMock(success=False, error="poison batch", content="")

    async def route_call(*, call_site_id, messages, **kwargs):
        return down if "/f0.py" in messages[0]["content"] else ok

    router = AsyncMock()
    router.route_call.side_effect = route_call

    result = await process_pending_observations(store=AsyncMock(), router=router)

    assert result.observations_sent == 5  # the good session went through
    assert len(_kept(bad)) == 5  # the failing batch is kept
    assert not good.exists() and _kept(good) == []


@pytest.mark.asyncio
async def test_a_cancel_keeps_progress_already_made(sessions_root, monkeypatch):
    import asyncio

    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 30)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    calls = 0
    ok = MagicMock(success=True, error=None, content=json.dumps({"notes": []}))

    async def route_call(*, call_site_id, messages, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError  # server shutdown during the second batch
        return ok

    router = AsyncMock()
    router.route_call.side_effect = route_call

    with pytest.raises(asyncio.CancelledError):
        await process_pending_observations(store=AsyncMock(), router=router)

    # the first batch of 15 is not re-sent next run; the rest is kept
    assert _kept(f) == [_obs(i) for i in range(15, 30)]


@pytest.mark.asyncio
async def test_an_unreadable_file_is_left_whole(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 5)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    monkeypatch.setattr(mod, "_read_lines", lambda path: None)

    await process_pending_observations(store=AsyncMock(), router=_router())

    assert f.read_text().splitlines() == [_obs(i) for i in range(5)]


@pytest.mark.asyncio
async def test_kept_lines_restored_after_newer_ones_are_sent_in_stamp_order(
    sessions_root, monkeypatch
):
    import genesis.memory.session_observer as mod

    d = sessions_root / "sid-a"
    d.mkdir()
    f = d / "tool_observations.jsonl"
    # a newer line first (the hook wrote it after an earlier run kept older ones)
    f.write_text(_obs(9) + "\n" + _obs(1) + "\n" + _obs(2) + "\n")
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    router = _router(notes=0)

    await process_pending_observations(store=AsyncMock(), router=router)

    prompt = router.route_call.await_args.kwargs["messages"][0]["content"]
    assert prompt.index("/f1.py") < prompt.index("/f2.py") < prompt.index("/f9.py")


@pytest.mark.asyncio
async def test_a_large_backlog_is_reported(sessions_root, monkeypatch, caplog):
    import logging

    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 40)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    monkeypatch.setattr(mod, "MAX_OBS_PER_TICK", 5)
    monkeypatch.setattr(mod, "BACKLOG_WARN_LINES", 30)

    with caplog.at_level(logging.WARNING):
        await process_pending_observations(store=AsyncMock(), router=_router())

    assert any("backlog: 35 lines kept" in r.getMessage() for r in caplog.records)



# ── round 1 (#5489): backlog file, late appends, batch boundary ──


@pytest.mark.asyncio
async def test_the_backlog_never_grows_the_hooks_own_file(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 40)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    monkeypatch.setattr(mod, "MAX_OBS_PER_TICK", 15)

    await process_pending_observations(store=AsyncMock(), router=_router())

    assert not f.exists()  # the hook's size gate sees only new activity
    assert _kept(f) == [_obs(i) for i in range(15, 40)]

    # the next run sends from the backlog first, then what the hook wrote since
    f.write_text(_obs(99) + "\n")
    router = _router(notes=0)
    await process_pending_observations(store=AsyncMock(), router=router)
    prompt = router.route_call.await_args_list[0].kwargs["messages"][0]["content"]
    assert "/f15.py" in prompt and "/f99.py" not in prompt


@pytest.mark.asyncio
async def test_a_hook_append_after_the_snapshot_is_kept(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 3)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    processing = f.with_suffix(".jsonl.processing")
    real_send = mod._send_batch

    async def send_then_late_append(*args, **kwargs):
        # a hook that opened the file before the rename appends to the renamed file
        with open(processing, "a") as late:
            late.write(_obs(50) + "\n")
        return await real_send(*args, **kwargs)

    monkeypatch.setattr(mod, "_send_batch", send_then_late_append)

    await process_pending_observations(store=AsyncMock(), router=_router())

    assert not processing.exists()
    assert _kept(f) == [_obs(50)]


@pytest.mark.asyncio
async def test_a_malformed_reply_keeps_the_batch_and_the_run_goes_on(sessions_root, monkeypatch):
    import os

    import genesis.memory.session_observer as mod

    bad = _session_file(sessions_root, "sid-bad", 3)
    good = _session_file(sessions_root, "sid-good", 3, start=100)
    os.utime(bad, (1_000_000, 1_000_000))
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [bad, good])

    malformed = MagicMock(success=True, error=None, content=json.dumps({"notes": None}))
    fine = MagicMock(success=True, error=None, content=json.dumps({"notes": []}))

    async def route_call(*, call_site_id, messages, **kwargs):
        return malformed if "/f0.py" in messages[0]["content"] else fine

    router = AsyncMock()
    router.route_call.side_effect = route_call

    result = await process_pending_observations(store=AsyncMock(), router=router)

    assert result.observations_sent == 3  # the good session still went through
    assert _kept(bad) == [_obs(i, "sid-bad") for i in range(3)]


@pytest.mark.asyncio
async def test_a_file_that_is_not_utf8_is_kept_whole_and_others_go_on(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    broken = sessions_root / "sid-bad"
    broken.mkdir()
    raw = broken / "tool_observations.jsonl"
    raw.write_bytes(b"\xff\xfe not utf-8\n")
    good = _session_file(sessions_root, "sid-good", 3, start=100)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [raw, good])

    result = await process_pending_observations(store=AsyncMock(), router=_router(notes=0))

    # Kept whole under its own name: putting it back where the hook writes would
    # leave the session unreadable on every later run.
    kept = list(broken.glob("*.undecodable*"))
    assert len(kept) == 1 and kept[0].read_bytes() == b"\xff\xfe not utf-8\n"
    assert not raw.exists()
    assert result.observations_sent == 3


# ── evidence rule: completed-state claims are checked (plan rev 3, PR 2) ──
# Round 2 (owner, 2026-12-27): GitHub decides. A claim holds when the forge
# shows the transition at a time inside the batch's recorded activity window;
# no shell text is read.


def _note_router(note: dict):
    response = MagicMock(success=True, error=None, content=json.dumps({"notes": [note]}))
    router = AsyncMock()
    router.route_call.return_value = response
    return router


def _gh(monkeypatch, answer):
    """Fake forge at the real seam: records each full command line; answer(number)."""
    calls = []

    async def run_gh_checked(*args, timeout=None):
        calls.append(args)
        return answer(int(args[3]))

    monkeypatch.setattr("genesis.recon.gh_cli.run_gh_checked", run_gh_checked)
    monkeypatch.setattr("genesis.env.github_user", lambda: "owner")
    monkeypatch.setattr("genesis.env.github_public_repo", lambda: "repo")
    return calls


async def _store_one(
    sessions_root, monkeypatch, note, ts=1_000.0, command="gh pr view 5391", output="", extra_ts=()
):
    import genesis.memory.session_observer as mod

    d = sessions_root / "sid-a"
    d.mkdir()
    f = d / "tool_observations.jsonl"
    rows = [
        {
            "tool_name": "Bash",
            "key_info": {"command": command},
            "output_summary": output,
            "ts": ts,
            "session_id": "sid-a",
        }
    ]
    rows += [
        {"tool_name": "Read", "key_info": {}, "output_summary": "", "ts": t, "session_id": "sid-a"}
        for t in extra_ts
    ]
    f.write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    store = AsyncMock()
    await process_pending_observations(store=store, router=_note_router(note))
    return store.store.await_args.kwargs


def _claim(pr=5391, action="merged", repo=None):
    return {"pr": pr, "repo": repo, "action": action}


def _merge_note(outcome="completed", claims=None):
    return {
        "title": "Merged PR #5391",
        "type": "feature",
        "outcome": outcome,
        "claims": [_claim()] if claims is None else claims,
        "narrative": "PR #5391 was merged.",
        "files": [],
        "concepts": [],
    }


_MERGE = "gh pr merge 5391 --squash --admin"


def _repo_arg(call) -> str:
    return next(a for a in call if a.startswith("--repo="))


@pytest.mark.asyncio
async def test_a_claim_github_shows_merged_in_the_batch_window_is_kept_without_a_command(
    sessions_root, monkeypatch
):
    # the batch only read the PR; GitHub shows it merged while the batch ran
    calls = _gh(monkeypatch, _merged_at())
    kw = await _store_one(sessions_root, monkeypatch, _merge_note())
    assert calls[0][:4] == ("gh", "pr", "view", "5391")
    assert "outcome:completed" in kw["tags"]
    assert kw["content"].startswith("[feature] Merged PR #5391")


@pytest.mark.asyncio
async def test_the_forge_is_asked_with_the_real_command_and_owner_repo(sessions_root, monkeypatch):
    calls = _gh(
        monkeypatch,
        lambda n: (True, json.dumps({"state": "MERGED", "mergedAt": "1970-01-01T00:10:00Z"})),
    )
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), command=_MERGE)
    assert calls[0][:4] == ("gh", "pr", "view", "5391")
    assert _repo_arg(calls[0]) == "--repo=owner/repo"
    assert "outcome:completed" in kw["tags"]
    assert kw["content"].startswith("[feature] Merged PR #5391")


@pytest.mark.asyncio
async def test_a_merge_the_forge_does_not_confirm_is_unconfirmed(sessions_root, monkeypatch):
    _gh(monkeypatch, lambda n: (True, json.dumps({"state": "OPEN", "mergedAt": None})))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), command=_MERGE)
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" in kw["content"]


@pytest.mark.asyncio
async def test_a_merge_well_after_the_batch_ended_does_not_count(sessions_root, monkeypatch):
    # merged at t=1,800 s; the batch ended at t=1,000 s (slack 120 s)
    _gh(monkeypatch, _merged_at("1970-01-01T00:30:00Z"))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), ts=1_000.0, command=_MERGE)
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" in kw["content"]  # the note said so before it was so


@pytest.mark.asyncio
async def test_a_pr_merged_before_the_batch_began_does_not_count(sessions_root, monkeypatch):
    # merged at t=0; the batch's first activity was recorded at t=1,000 s, so it
    # began no earlier than 1,000 - 600 - 120 s
    _gh(monkeypatch, _merged_at("1970-01-01T00:00:00Z"))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), ts=1_000.0, command=_MERGE)
    assert "outcome:observed" in kw["tags"]  # not this batch's doing
    assert "[unconfirmed]" not in kw["content"]  # but the statement is true


@pytest.mark.asyncio
async def test_an_earlier_close_is_true_and_unmarked_too(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(closed="1970-01-01T00:00:00Z"))
    note = _merge_note(claims=[_claim(action="closed")]) | {"title": "Closed PR #5391", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note, ts=1_000.0)
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" not in kw["content"]


@pytest.mark.asyncio
async def test_one_unconfirmed_claim_marks_a_note_with_an_earlier_one(sessions_root, monkeypatch):
    def answer(n):
        if n == 1:
            return _merged_at("1970-01-01T00:00:00Z")(n)  # before the batch
        return True, json.dumps({"state": "OPEN", "mergedAt": None, "closedAt": None})

    _gh(monkeypatch, answer)
    note = _merge_note(claims=[_claim(1), _claim(2)]) | {"title": "Merged PR #1 and PR #2", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note, ts=1_000.0)
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" in kw["content"]


@pytest.mark.asyncio
async def test_an_observed_note_about_an_earlier_merge_is_not_marked(sessions_root, monkeypatch):
    _gh(monkeypatch, _merged_at("1970-01-01T00:00:00Z"))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(outcome="observed"), ts=1_000.0)
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" not in kw["content"]


@pytest.mark.asyncio
async def test_the_window_spans_every_observation_of_the_batch(sessions_root, monkeypatch):
    # merged at t=4,800 s: after the first observation, before the last (5,000 s)
    _gh(monkeypatch, _merged_at("1970-01-01T01:20:00Z"))
    kw = await _store_one(
        sessions_root, monkeypatch, _merge_note(), ts=1_000.0, extra_ts=(5_000.0,)
    )
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ts", [None, "1000", True, float("nan"), float("inf")])
async def test_a_batch_with_no_usable_timestamp_stores_observed_without_asking(
    sessions_root, monkeypatch, ts
):
    calls = _gh(monkeypatch, _merged_at())
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), ts=ts)
    assert calls == []
    assert "outcome:observed" in kw["tags"]


def test_the_batch_window_ignores_unusable_stamps_and_caps_the_end_at_now():
    import time

    from genesis.memory.session_observer import _batch_window

    assert _batch_window([{"ts": 100.0}, {"ts": 200}, {"ts": float("nan")}, {"ts": True}]) == (
        100.0 - 600.0 - 120.0,
        200 + 120.0,
    )
    assert _batch_window([{"ts": "1"}, {}]) is None
    future = time.time() + 86_400
    start, end = _batch_window([{"ts": future}])
    assert end <= time.time() + 120.0 + 1
    assert start > end  # a stamp in the future confirms nothing


@pytest.mark.asyncio
async def test_an_unreachable_forge_stores_the_weaker_claim(sessions_root, monkeypatch):
    _gh(monkeypatch, lambda n: (False, ""))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), command=_MERGE)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_note_without_a_pr_state_claim_is_not_checked(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, lambda n: (False, ""))
    note = {
        "title": "Edited core.py",
        "type": "bugfix",
        "outcome": "completed",
        "narrative": "Over-fetch when filters are active.",
        "files": [],
        "concepts": [],
    }
    kw = await _store_one(sessions_root, monkeypatch, note, command=_MERGE)
    assert calls == []
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
async def test_missing_outcome_is_stored_as_observed(sessions_root, monkeypatch):
    _gh(monkeypatch, lambda n: (False, ""))
    note = {
        "title": "Ran the deploy",
        "type": "configuration",
        "narrative": "n",
        "files": [],
        "concepts": [],
    }
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" not in kw["content"]


@pytest.mark.asyncio
async def test_an_attempted_note_says_so_after_its_type(sessions_root, monkeypatch):
    _gh(monkeypatch, lambda n: (False, ""))
    note = {
        "title": "Deploy failed",
        "type": "configuration",
        "outcome": "attempted",
        "narrative": "n",
        "files": [],
        "concepts": [],
    }
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert kw["content"].startswith("[configuration] [attempted] Deploy failed")
    assert "outcome:attempted" in kw["tags"]


def test_the_prompt_states_the_evidence_rule():
    from genesis.memory.session_observer import OBSERVER_PROMPT

    assert "Evidence rule" in OBSERVER_PROMPT and '"outcome"' in OBSERVER_PROMPT


# ── round 1: every claimed pull request, its own action ──


def _merged_at(iso="1970-01-01T00:10:00Z"):
    return lambda n: (True, json.dumps({"state": "MERGED", "mergedAt": iso, "closedAt": iso}))


@pytest.mark.asyncio
async def test_a_second_claimed_pr_github_does_not_show_merged_downgrades_the_note(
    sessions_root, monkeypatch
):
    def answer(n):
        if n == 5391:
            return _merged_at()(n)
        return True, json.dumps({"state": "OPEN", "mergedAt": None, "closedAt": None})

    _gh(monkeypatch, answer)
    note = _merge_note(claims=[_claim(5391), _claim(5392)])
    kw = await _store_one(sessions_root, monkeypatch, note, command=_MERGE)
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" in kw["content"]


@pytest.mark.asyncio
async def test_a_spelled_out_pull_request_claim_is_checked(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, _merged_at())
    note = {
        "title": "Merged pull request 5391",
        "type": "feature",
        "outcome": "completed",
        "narrative": "n",
        "files": [],
        "concepts": [],
    }
    kw = await _store_one(sessions_root, monkeypatch, note)  # no claim listed
    assert calls == []
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_pr_claim_with_no_number_is_not_kept_as_completed(sessions_root, monkeypatch):
    _gh(monkeypatch, _merged_at())
    note = {
        "title": "Merged the PR",
        "type": "feature",
        "outcome": "completed",
        "narrative": "n",
        "files": [],
        "concepts": [],
    }
    kw = await _store_one(sessions_root, monkeypatch, note, command=_MERGE)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_closed_issue_is_not_a_pull_request_claim(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, _merged_at())
    note = {
        "title": "Closed issue #40 after the fix",
        "type": "bugfix",
        "outcome": "completed",
        "narrative": "n",
        "files": [],
        "concepts": [],
    }
    kw = await _store_one(sessions_root, monkeypatch, note, command="gh issue close 40")
    assert calls == []
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
async def test_no_run_budget_left_stores_observed_without_asking(monkeypatch):
    import time

    from genesis.memory.session_observer import SessionNote, _claims_verdict

    calls = _gh(monkeypatch, _merged_at())
    note = SessionNote(
        title="Merged PR #5391",
        note_type="feature",
        narrative="n",
        outcome="completed",
        claims=[(5391, None, "merged")],
    )
    window = (0.0, 2_000.0)
    assert await _claims_verdict(note, window, time.monotonic() - 1) == "unconfirmed"
    assert calls == []
    assert await _claims_verdict(note, window, time.monotonic() + 60) == "confirmed"
    assert len(calls) == 1  # asked once the budget allowed it


# ── round 2: the model lists its claims; each is checked on its own ──


def _forge(merged=None, closed=None):
    state = "MERGED" if merged else ("CLOSED" if closed else "OPEN")
    return lambda n: (True, json.dumps({"state": state, "mergedAt": merged, "closedAt": closed}))


_IN_WINDOW = "1970-01-01T00:16:00Z"  # 960 s; the batch's activity was recorded at 1,000 s


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [[_claim()], []])
async def test_a_merge_claim_is_not_kept_by_a_close(sessions_root, monkeypatch, claims):
    # listed, or only in the prose: "closing the loop" must not let the close stand for a merge
    _gh(monkeypatch, _forge(closed=_IN_WINDOW))
    note = _merge_note(claims=claims) | {
        "title": "Merged PR #5391, closing the loop",
        "narrative": "n",
    }
    kw = await _store_one(sessions_root, monkeypatch, note, command="gh pr close 5391")
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_each_claim_needs_its_own_action(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(closed=_IN_WINDOW))
    note = _merge_note(claims=[_claim(1), _claim(2, "closed")]) | {
        "title": "Merged PR #1 and closed PR #2",
        "narrative": "n",
    }
    kw = await _store_one(
        sessions_root, monkeypatch, note, command="gh pr close 1 && gh pr close 2"
    )
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_claim_on_a_repo_the_note_does_not_name_does_not_cover_it(
    sessions_root, monkeypatch
):
    # "Merged PR #5391" reads as this repository; a claim pointed at another
    # repository's same-numbered PR must not confirm it
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(claims=[_claim(repo="other/voice")]))
    assert calls == []
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" in kw["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["Merged PR #5391 in evil/voice", "Merged PR #5391 in other/voice2"])
async def test_a_lookalike_repo_name_in_the_prose_does_not_cover_a_claim(
    sessions_root, monkeypatch, title
):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    claim = _claim(repo="il/voice" if "evil" in title else "other/voice")
    note = _merge_note(claims=[claim]) | {"title": title, "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert calls == []
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("title", [
    "Merged other/voice#5391",
    "Merged https://github.com/other/voice/pull/5391",
])
async def test_a_null_repo_claim_does_not_cover_a_pr_tied_to_another_repo(
    sessions_root, monkeypatch, title
):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[_claim()]) | {"title": title, "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert calls == []
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("title", [
    "Merged PR #5391 in other/voice",
    "Merged other/voice PR #5391",
])
async def test_a_null_claim_does_not_cover_a_pr_the_words_place_in_another_repo(
    sessions_root, monkeypatch, title
):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[_claim()]) | {"title": title, "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert calls == []
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_file_path_after_a_pr_is_not_its_repository(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[_claim()]) | {
        "title": "Merged PR #5391 in src/genesis/memory/session_observer.py", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("title", [
    "Merged PR #5391 in other/voice",
    "Merged other/voice#5391",
    "Merged https://github.com/other/voice/pull/5391",
    "Merged the PR",
])
async def test_a_claim_on_another_repo_is_never_confirmed(sessions_root, monkeypatch, title):
    # even when the prose names that repository: only the configured one is asked
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[_claim(repo="other/voice")]) | {"title": title, "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert calls == []
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" in kw["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("title", "kept"), [
    ("Merged PR #1 and PR #2", True),
    ("Merged PR #1 in a/b and PR #2", False),
])
async def test_each_pr_in_a_sentence_is_bound_to_its_own_repo(
    sessions_root, monkeypatch, title, kept
):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[_claim(1), _claim(2)]) | {"title": title, "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert ("outcome:completed" if kept else "outcome:observed") in kw["tags"]


@pytest.mark.asyncio
async def test_a_list_after_a_repo_reference_names_each_pr(sessions_root, monkeypatch):
    # "owner/repo#1 and 2": 2 is a pull request too and has no claim
    _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[_claim(1)]) | {"title": "Merged owner/repo#1 and 2", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_claim_naming_the_configured_repo_covers_unnamed_prose(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(claims=[_claim(repo="Owner/Repo")]))
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_close_claim_on_a_merged_pr_is_not_kept(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW, closed=_IN_WINDOW))
    note = _merge_note(claims=[_claim(action="closed")]) | {
        "title": "Closed PR #5391",
        "narrative": "n",
    }
    kw = await _store_one(sessions_root, monkeypatch, note, command="gh pr close 5391")
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_close_claim_github_shows_closed_is_kept(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(closed=_IN_WINDOW))
    note = _merge_note(claims=[_claim(action="closed")]) | {
        "title": "Closed PR #5391",
        "narrative": "n",
    }
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        [{"pr": "5391", "repo": None, "action": "merged"}],
        [{"pr": True, "repo": None, "action": "merged"}],
        [{"pr": 5391, "repo": None, "action": "merge"}],
        [{"pr": 5391, "repo": "not a repo", "action": "merged"}],
        [5391],
        {"pr": 5391, "action": "merged"},
    ],
)
async def test_a_malformed_claim_is_stored_observed(sessions_root, monkeypatch, claims):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(claims=claims), command=_MERGE)
    assert calls == []
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_pr_named_without_a_merge_or_close_claim_stays_completed(
    sessions_root, monkeypatch
):
    calls = _gh(monkeypatch, _forge())
    note = {
        "title": "Fixed merge conflict in PR #5391",
        "type": "bugfix",
        "outcome": "completed",
        "claims": [],
        "narrative": "Rebased onto main; the tests shown passed.",
        "files": [],
        "concepts": [],
    }
    kw = await _store_one(sessions_root, monkeypatch, note, command="git merge origin/main")
    assert calls == []
    assert "outcome:completed" in kw["tags"]


def test_the_prompt_asks_for_structured_claims():
    from genesis.memory.session_observer import OBSERVER_PROMPT

    assert '"claims"' in OBSERVER_PROMPT and '"action": "merged" or "closed"' in OBSERVER_PROMPT


# ── re-review: prose the claims do not cover; a null repo is this repository ──


@pytest.mark.asyncio
async def test_a_merged_pr_left_out_of_the_claims_downgrades_the_note(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[_claim(2)]) | {"title": "Merged PR #1 and PR #2", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note, command="gh pr merge 2")
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["Landed PR #5391", "Shipped pull request 5391"])
async def test_landed_or_shipped_wording_needs_a_claim(sessions_root, monkeypatch, title):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[]) | {"title": title, "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note, command=_MERGE)
    assert calls == []
    assert "outcome:observed" in kw["tags"]


def test_the_prompt_says_a_null_repo_is_this_repository():
    from genesis.memory.session_observer import OBSERVER_PROMPT

    assert "repo null means this repository" in OBSERVER_PROMPT


@pytest.mark.asyncio
@pytest.mark.parametrize("link", ["fixes #12", "closes #12", "resolves #12"])
async def test_an_issue_link_beside_a_claimed_merge_is_not_an_unclaimed_pr(
    sessions_root, monkeypatch, link
):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note() | {"title": f"Merged PR #5391 ({link})", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note, command=_MERGE)
    assert "outcome:completed" in kw["tags"]


# ── round 2 review: the prose is matched to the claim's action, every note ──


@pytest.mark.asyncio
async def test_a_merge_sentence_is_not_covered_by_a_confirmed_close(sessions_root, monkeypatch):
    # Codex P2: "Merged PR #5391" with a closed claim GitHub confirms
    _gh(monkeypatch, _forge(closed=_IN_WINDOW))
    note = _merge_note(claims=[_claim(action="closed")])
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" in kw["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "title",
    [
        "Merge of PR #5391 completed successfully",
        "PR #5391 merge succeeded",
    ],
)
async def test_a_merge_stated_without_the_word_merged_needs_a_claim(
    sessions_root, monkeypatch, title
):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[]) | {"title": title, "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert calls == []
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_every_number_in_a_list_of_merged_prs_needs_a_claim(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[_claim(5391)]) | {
        "title": "Merged PRs 5391 and 5392",
        "narrative": "n",
    }
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "title",
    [
        "Merged main into PR #5391's branch",
        "PR #5391 is not merged yet",
        "PR #5391 is ready to be merged",
    ],
)
async def test_wording_that_claims_no_transition_needs_no_claim(sessions_root, monkeypatch, title):
    calls = _gh(monkeypatch, _forge())
    note = _merge_note(claims=[]) | {"title": title, "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert calls == []
    assert "outcome:completed" in kw["tags"]
    assert "[unconfirmed]" not in kw["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["observed", "attempted"])
async def test_a_note_not_tagged_completed_still_gets_the_marker(
    sessions_root, monkeypatch, outcome
):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(outcome=outcome, claims=[]))
    assert calls == []
    assert f"outcome:{outcome}" in kw["tags"]
    assert kw["content"].startswith("[feature] [unconfirmed] Merged PR #5391")


@pytest.mark.asyncio
async def test_an_observed_note_whose_claim_holds_gets_no_marker(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(outcome="observed"))
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" not in kw["content"]


@pytest.mark.asyncio
async def test_a_close_word_elsewhere_in_the_sentence_does_not_cover_a_merge(
    sessions_root, monkeypatch
):
    # the PR is nearest "Merged"; "closed" belongs to the issue
    _gh(monkeypatch, _forge(closed=_IN_WINDOW))
    note = _merge_note(claims=[_claim(action="closed")]) | {
        "title": "Merged PR #5391 and closed issue #12", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_merge_word_after_the_number_also_binds_it(sessions_root, monkeypatch):
    # "closed" precedes PR #5391 but belongs to the issue; "merged" follows it
    _gh(monkeypatch, _forge(closed=_IN_WINDOW))
    note = _merge_note(claims=[_claim(action="closed")]) | {
        "title": "Closed issue #12 after PR #5391 merged", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("title", [
    "Merged and closed PR #5391",
    "Squash-merged, then closed PR #5391",
    "PR #5391 closed after being merged",
    "Merged and closed related PRs #5391 and #5392",
])
async def test_every_state_word_around_a_pr_binds_it(sessions_root, monkeypatch, title):
    # a "closed" claim cannot cover a PR the sentence also says was merged
    _gh(monkeypatch, _forge(closed=_IN_WINDOW))
    note = _merge_note(claims=[_claim(5391, "closed"), _claim(5392, "closed")]) | {
        "title": title, "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_merged_and_closed_prs_in_one_sentence_each_take_their_own_word(
    sessions_root, monkeypatch
):
    def answer(n):
        return _forge(merged=_IN_WINDOW)(n) if n == 1 else _forge(closed=_IN_WINDOW)(n)

    _gh(monkeypatch, answer)
    note = _merge_note(claims=[_claim(1), _claim(2, "closed")]) | {
        "title": "Merged PR #1 and closed PR #2", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("title", [
    "Merged PRs 5391, 5392, and 5393",
    "Merged #5391 and 5393",
    "Merged PRs (5391, 5393)",
    "Merged PR 5391 + 5393",
])
async def test_every_list_form_names_each_pr(sessions_root, monkeypatch, title):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[_claim(5391), _claim(5392)]) | {"title": title, "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:observed" in kw["tags"]  # 5393 has no claim


@pytest.mark.asyncio
async def test_a_closed_sentence_is_covered_by_a_merged_claim(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW, closed=_IN_WINDOW))
    note = _merge_note(claims=[_claim()]) | {"title": "Closed PR #5391", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_reopened_pr_does_not_confirm_a_close(sessions_root, monkeypatch):
    _gh(monkeypatch, lambda n: (True, json.dumps(
        {"state": "OPEN", "mergedAt": None, "closedAt": _IN_WINDOW})))
    note = _merge_note(claims=[_claim(action="closed")]) | {"title": "Closed PR #5391", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_merge_time_on_a_pr_github_does_not_call_merged_is_not_trusted(
    sessions_root, monkeypatch
):
    _gh(monkeypatch, lambda n: (True, json.dumps(
        {"state": "OPEN", "mergedAt": _IN_WINDOW, "closedAt": None})))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note())
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_later_list_member_is_bound_by_the_word_before_the_list(
    sessions_root, monkeypatch
):
    # "Merged PRs #5391 and #5392": #5392 has no state word of its own and
    # takes "Merged", so a closed claim on it does not cover it
    def answer(n):
        return _forge(merged=_IN_WINDOW)(n) if n == 5391 else _forge(closed=_IN_WINDOW)(n)

    _gh(monkeypatch, answer)
    note = _merge_note(claims=[_claim(5391), _claim(5392, "closed")]) | {
        "title": "Merged PRs #5391 and #5392", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:observed" in kw["tags"]


def test_a_positional_retrieval_result_keeps_its_memory_class():
    from genesis.memory.types import RetrievalResult

    r = RetrievalResult(
        "m", "c", "s", "episodic", 1.0, None, None, 0.0, {}, None, None, None, None, "rule"
    )
    assert r.memory_class == "rule"
    assert r.tags == ()


@pytest.mark.asyncio
async def test_loading_and_settling_run_off_the_event_loop(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 3)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    dispatched = []
    real_to_thread = mod.asyncio.to_thread

    async def spy(fn, *a, **k):
        dispatched.append(fn)
        return await real_to_thread(fn, *a, **k)

    monkeypatch.setattr(mod.asyncio, "to_thread", spy)

    await process_pending_observations(store=AsyncMock(), router=_router())

    assert mod._load_sessions in dispatched and mod._settle_all in dispatched


@pytest.mark.asyncio
async def test_an_unchanged_backlog_is_not_rewritten(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 3)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    await process_pending_observations(store=AsyncMock(), router=_router(success=False))
    backlog = f.with_name(mod.BACKLOG_NAME)
    before = backlog.stat().st_ino

    result = await process_pending_observations(store=AsyncMock(), router=_router(success=False))

    assert result.observations_kept == 3
    assert backlog.stat().st_ino == before  # same file: nothing sent, nothing rewritten


@pytest.mark.asyncio
async def test_a_snapshot_left_beside_its_backlog_is_not_read_twice(sessions_root, monkeypatch):
    """A run that died after writing the backlog and before removing the
    renamed hook file leaves both; the shared lines are taken once."""
    import genesis.memory.session_observer as mod

    d = sessions_root / "sid-a"
    d.mkdir()
    active = d / "tool_observations.jsonl"
    (d / "tool_observations.jsonl.processing").write_text(
        "\n".join(_obs(i) for i in range(3)) + "\n"
    )
    (d / mod.BACKLOG_NAME).write_text("\n".join(_obs(i) for i in (1, 2)) + "\n")
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [active])
    monkeypatch.setattr(mod, "_recover_stale_processing_files", lambda: None)

    result = await process_pending_observations(store=AsyncMock(), router=_router())

    assert result.observations_read == 3
    assert result.observations_sent == 3
    assert _kept(active) == []


@pytest.mark.asyncio
async def test_a_fresh_stranded_snapshot_is_not_replaced_by_the_next_rename(
    sessions_root, monkeypatch
):
    """A run killed mid-tick leaves its renamed file, stamped fresh, so stale
    recovery skips it; the next run must not rename the new hook file over it."""
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 2, start=10)  # the hook's new file
    f.with_name("tool_observations.jsonl.processing").write_text(
        "\n".join(_obs(i) for i in range(3)) + "\n"
    )
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])

    result = await process_pending_observations(store=AsyncMock(), router=_router(success=False))

    assert result.observations_sent == 0
    assert _kept(f) == [_obs(i) for i in (0, 1, 2, 10, 11)]
    assert not f.with_name("tool_observations.jsonl.processing").exists()


@pytest.mark.asyncio
async def test_an_undecodable_stale_snapshot_is_kept_as_its_own_file(
    sessions_root, caplog
):
    """Stale recovery would append a stranded file into a recreated hook file
    as bytes; one that is not UTF-8 would make the merged file fail the strict
    read on every later run. It is quarantined instead, and the session's
    readable lines still go through."""
    import logging
    import os
    import time

    bad = _session_file(sessions_root, "sid-a", 1)
    stranded = bad.with_name("tool_observations.jsonl.processing")
    stranded.write_bytes(b"\xff\xfe not utf-8\n")
    old = time.time() - 2 * 3600
    os.utime(stranded, (old, old))
    _session_file(sessions_root, "sid-b", 3)

    with caplog.at_level(logging.WARNING):
        result = await process_pending_observations(
            store=AsyncMock(), router=_router(notes=0)
        )

    kept = list((sessions_root / "sid-a").glob("*.undecodable*"))
    assert len(kept) == 1 and kept[0].read_bytes() == b"\xff\xfe not utf-8\n"
    assert not stranded.exists()
    assert any(str(kept[0]) in r.getMessage() for r in caplog.records)  # location logged
    assert result.observations_sent == 4  # sid-a's readable line + sid-b's three
    assert _kept(bad) == []  # the readable line went through, nothing left waiting


@pytest.mark.asyncio
async def test_a_plain_text_reply_keeps_the_batch(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 3)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    router = AsyncMock()
    router.route_call.return_value = MagicMock(
        success=True, error=None, content="No notes to report."
    )

    result = await process_pending_observations(store=AsyncMock(), router=router)

    assert result.observations_sent == 0
    assert _kept(f) == [_obs(i) for i in range(3)]


@pytest.mark.asyncio
async def test_two_failing_sessions_do_not_starve_a_healthy_one(sessions_root, monkeypatch):
    import os

    import genesis.memory.session_observer as mod

    bad1 = _session_file(sessions_root, "sid-bad1", 2)
    bad2 = _session_file(sessions_root, "sid-bad2", 2, start=50)
    good = _session_file(sessions_root, "sid-good", 2, start=100)
    os.utime(bad1, (1_000_000, 1_000_000))
    os.utime(bad2, (1_000_001, 1_000_001))  # both older than the healthy session
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [bad1, bad2, good])

    malformed = MagicMock(success=True, error=None, content=json.dumps({"notes": None}))
    fine = MagicMock(success=True, error=None, content=json.dumps({"notes": []}))

    async def route_call(*, call_site_id, messages, **kwargs):
        return fine if "/f100.py" in messages[0]["content"] else malformed

    router = AsyncMock()
    router.route_call.side_effect = route_call

    first = await process_pending_observations(store=AsyncMock(), router=router)
    assert first.observations_sent == 0  # the two failures ended this run

    second = await process_pending_observations(store=AsyncMock(), router=router)
    assert second.observations_sent == 2  # the healthy session now goes first
    assert not good.exists() and _kept(good) == []
    assert len(_kept(bad1)) == 2 and len(_kept(bad2)) == 2


@pytest.mark.asyncio
async def test_a_cancel_while_folding_leaves_no_file_renamed(sessions_root, monkeypatch):
    """Folding stranded files happens before any rename, so a cancel during
    it leaves every session's hook file where the finder looks for it."""
    import asyncio

    import genesis.memory.session_observer as mod

    first = _session_file(sessions_root, "sid-a", 2)
    second = _session_file(sessions_root, "sid-b", 2, start=10)
    second.with_name("tool_observations.jsonl.processing").write_text(_obs(5, "sid-b") + "\n")
    find = mod._find_observation_files
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [first, second])
    started = asyncio.Event()
    real_to_thread = mod.asyncio.to_thread

    async def to_thread(fn, *a, **k):
        if fn is mod._fold_all_stranded:
            started.set()
            await asyncio.sleep(30)
        return await real_to_thread(fn, *a, **k)

    monkeypatch.setattr(mod.asyncio, "to_thread", to_thread)
    task = asyncio.ensure_future(process_pending_observations(store=AsyncMock(), router=_router()))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert first.exists() and second.exists()
    assert not first.with_name("tool_observations.jsonl.processing").exists()
    assert set(find()) == {first, second}  # the production finder still sees both


@pytest.mark.asyncio
async def test_a_line_that_is_not_an_observation_is_skipped_not_fatal(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 2)
    good = f.read_text()
    f.write_text("5\n[]\n" + json.dumps({"tool_name": "Read", "key_info": None, "ts": 0.5}) + "\n" + good)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])

    result = await process_pending_observations(store=AsyncMock(), router=_router())

    assert result.invalid_lines == 2
    assert result.observations_sent == 3  # the null key_info line and the two good ones
    assert _kept(f) == []


# ── round 2 (#5628): remaining loss windows and a stuck-batch warning ──


@pytest.mark.asyncio
async def test_a_leftover_snapshot_without_a_live_file_is_folded_before_any_rename(
    sessions_root, monkeypatch
):
    """The fold must not depend on the hook's live file existing at fold time:
    if the hook creates it in the window, the rename would replace the snapshot."""
    import genesis.memory.session_observer as mod

    d = sessions_root / "sid-a"
    d.mkdir()
    (d / mod.BACKLOG_NAME).write_text(_obs(0) + "\n")
    (d / "tool_observations.jsonl.processing").write_text(_obs(1) + "\n")
    live = d / "tool_observations.jsonl"  # does not exist while the fold runs

    real_fold = mod._fold_all_stranded

    def fold_then_the_hook_writes(obs_files):
        blocked = real_fold(obs_files)
        live.write_text(_obs(2) + "\n")  # the hook creates its file in the window
        return blocked

    monkeypatch.setattr(mod, "_fold_all_stranded", fold_then_the_hook_writes)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [live])

    result = await process_pending_observations(store=AsyncMock(), router=_router())

    assert result.observations_read == 3  # the snapshot's line survived the rename
    assert result.observations_sent == 3
    assert _kept(live) == []


def test_the_rename_never_replaces_an_existing_snapshot(tmp_path):
    from genesis.memory.session_observer import _rename_no_replace

    live = tmp_path / "tool_observations.jsonl"
    live.write_text("live\n")
    snapshot = tmp_path / "tool_observations.jsonl.processing"
    snapshot.write_text("snapshot\n")

    assert _rename_no_replace(live, snapshot) is False
    assert snapshot.read_text() == "snapshot\n"  # nothing replaced
    assert live.read_text() == "live\n"

    snapshot.unlink()
    assert _rename_no_replace(live, snapshot) is True
    assert not live.exists() and snapshot.read_text() == "live\n"


@pytest.mark.asyncio
async def test_a_reply_with_only_titleless_notes_keeps_the_batch(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 3)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    router = AsyncMock()
    router.route_call.return_value = MagicMock(
        success=True, error=None, content=json.dumps({"notes": [{"type": "bugfix"}]})
    )

    result = await process_pending_observations(store=AsyncMock(), router=router)

    assert result.observations_sent == 0
    assert len(_kept(f)) == 3


@pytest.mark.asyncio
async def test_a_model_call_started_near_the_budget_is_cut_off_and_keeps_its_batch(
    sessions_root, monkeypatch
):
    import asyncio as _asyncio

    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 3)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    monkeypatch.setattr(mod, "MAX_PROCESSING_TIME_S", 0.05)

    async def slow_call(*, call_site_id, messages, **kwargs):
        await _asyncio.sleep(2)
        return MagicMock(success=True, error=None, content=json.dumps({"notes": []}))

    router = AsyncMock()
    router.route_call.side_effect = slow_call

    result = await process_pending_observations(store=AsyncMock(), router=router)

    assert result.observations_sent == 0
    assert result.errors == 1
    assert len(_kept(f)) == 3


@pytest.mark.asyncio
async def test_an_invalid_line_is_counted_once_when_its_chunk_is_settled(
    sessions_root, monkeypatch
):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 2)
    f.write_text("5\n" + f.read_text())  # one unparseable line before two good ones
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])

    first = await process_pending_observations(store=AsyncMock(), router=_router(success=False))
    assert first.invalid_lines == 0  # the chunk was kept, not settled
    assert len(_kept(f)) == 3

    second = await process_pending_observations(store=AsyncMock(), router=_router())
    assert second.invalid_lines == 1  # counted once, when the chunk went through


@pytest.mark.asyncio
async def test_a_batch_failing_twelve_runs_is_alerted_and_retried_every_twelfth(
    sessions_root, monkeypatch
):
    import genesis.memory.session_observer as mod

    f = _session_file(sessions_root, "sid-a", 2)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    router = _router(success=False)

    for _ in range(12):
        await process_pending_observations(store=AsyncMock(), router=router)

    assert mod._FAILED_RUNS["sid-a"] == 12
    assert mod.stuck_sessions() == {"sid-a": 12}

    # Visible outside the log: the health alerts carry it.
    from genesis.mcp import health_mcp
    from genesis.mcp.health import errors as health_errors

    monkeypatch.setattr(health_mcp, "_service", None)
    alerts, ids = await health_errors._compute_alerts()
    stuck = [a for a in alerts if a["id"] == "session_observer:stuck:sid-a"]
    assert len(stuck) == 1 and stuck[0]["severity"] == "WARNING"
    assert "session_observer:stuck:sid-a" in ids

    calls = router.route_call.await_count
    # count 12: the every-twelfth retry is attempted
    await process_pending_observations(store=AsyncMock(), router=router)
    assert router.route_call.await_count == calls + 1
    # counts 13..23 are skipped
    for _ in range(11):
        await process_pending_observations(store=AsyncMock(), router=router)
    assert router.route_call.await_count == calls + 1
    # count 24: retried again
    await process_pending_observations(store=AsyncMock(), router=router)
    assert router.route_call.await_count == calls + 2


# ── PR #5638 review: a cut-off call must still advance the chain ──


def _shipped_observer_profile():
    """The retry profile the shipped config wires to 21_session_observer."""
    from genesis.routing.config import load_config

    path = Path(__file__).resolve().parents[2] / "config" / "model_routing.yaml"
    cfg = load_config(path, check_api_keys=False)
    site = cfg.call_sites["21_session_observer"]
    return site, cfg.retry_profiles[site.retry_profile]


def test_the_observer_profile_fits_inside_the_run_budget():
    """The sizing the fallback guarantee rests on, locked against the shipped
    config: no same-provider retries, and even a provider admitted just
    inside the router's between-attempts gate finishes its per-attempt
    timeout before the run budget would cancel route_call — which is what
    used to lose the breaker failure and strand the chain."""
    import genesis.memory.session_observer as mod
    import genesis.memory.session_observer_config as cfg

    _site, profile = _shipped_observer_profile()

    assert profile.max_retries == 0
    assert profile.max_total_s == 170
    # The longest attempt the setting allows still finishes inside the run when
    # its rate gate lets it through at once (a gate wait is not covered: #6154)...
    assert profile.max_total_s + cfg.ATTEMPT_TIMEOUT_MAX_S <= mod.MAX_PROCESSING_TIME_S
    # ...and the shipped default leaves at least 10 s of slack.
    assert cfg.DEFAULTS["attempt_timeout_s"] == 60
    assert (
        profile.max_total_s + cfg.DEFAULTS["attempt_timeout_s"]
        <= mod.MAX_PROCESSING_TIME_S - 10
    )


@pytest.mark.asyncio
async def test_a_cut_off_call_still_advances_the_chain_to_a_fallback(
    sessions_root, monkeypatch
):
    """A slow first provider is cut off per-attempt, the router records its
    breaker failure, and the same run reaches the healthy fallback.

    Scaled timings through the REAL Router (not a mock of it): the shipped
    observer profile, a per-attempt timeout scaled to 50ms, and a delegate
    that honours ``timeout`` the way LiteLLMDelegate does (a bounded wait
    around the call, a 408 on expiry). Without the per-attempt timeout and
    with ``background``'s five attempts, the run budget cancelled the
    retries mid-call: no breaker failure, no fallback, and the next run
    restarted at the same provider.
    """
    import asyncio as _asyncio

    import genesis.memory.session_observer as mod
    from genesis.routing.circuit_breaker import CircuitBreakerRegistry
    from genesis.routing.degradation import DegradationTracker
    from genesis.routing.router import Router
    from genesis.routing.types import (
        BudgetStatus,
        CallResult,
        CallSiteConfig,
        ProviderConfig,
        RoutingConfig,
    )

    site_cfg, profile = _shipped_observer_profile()
    providers = {
        name: ProviderConfig(
            name=name, provider_type="test", model_id="m",
            is_free=True, rpm_limit=None, open_duration_s=120,
        )
        for name in ("slow", "healthy")
    }
    config = RoutingConfig(
        providers=providers,
        call_sites={
            "21_session_observer": CallSiteConfig(
                id="21_session_observer", chain=["slow", "healthy"],
                retry_profile=site_cfg.retry_profile,
            )
        },
        retry_profiles={site_cfg.retry_profile: profile},
    )
    breakers = CircuitBreakerRegistry(providers, persist=False, restore_state=False)

    class _Delegate:
        """The slow provider hangs past any timeout; the healthy one answers."""

        def __init__(self):
            self.calls: list[str] = []

        async def call(self, provider, model_id, messages, **kwargs):
            self.calls.append(provider)
            if provider == "slow":
                timeout = kwargs.get("timeout")
                try:
                    await _asyncio.wait_for(_asyncio.sleep(30), timeout=timeout)
                except TimeoutError:
                    return CallResult(
                        success=False, status_code=408,
                        error=f"litellm call exceeded hard timeout of {timeout}s",
                    )
                return CallResult(success=False, status_code=503, error="down")
            return CallResult(
                success=True, cost_usd=0.0,
                content=json.dumps({"notes": [{
                    "title": "via fallback", "type": "discovery",
                    "narrative": "n", "files": [], "concepts": [],
                }]}),
            )

    class _CostTracker:
        db = None

        async def check_budget(self):
            return BudgetStatus.UNDER_LIMIT

        async def record(self, *args, **kwargs):
            pass

    delegate = _Delegate()
    router = Router(
        config=config, breakers=breakers, cost_tracker=_CostTracker(),
        degradation=DegradationTracker(), delegate=delegate,
    )

    f = _session_file(sessions_root, "sid-a", 3)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    monkeypatch.setattr(mod, "MAX_PROCESSING_TIME_S", 2.0)  # scaled run budget
    monkeypatch.setattr(
        mod, "_load_settings",
        lambda: mod.session_observer_config.ObserverSettings(attempt_timeout_s=0.05),
    )

    result = await process_pending_observations(store=AsyncMock(), router=router)

    # One cut-off attempt at the slow provider, then the fallback served —
    # in the same run, inside the (scaled) run budget.
    assert delegate.calls == ["slow", "healthy"]
    # The router recorded the slow provider's failure on its way past it:
    # the breaker advances, so later runs stop restarting there blindly.
    assert breakers.get("slow").consecutive_failures == 1
    assert result.observations_sent == 3
    assert result.notes_stored == 1
    assert result.errors == 0


# ── PR #5638 review round 2: late batches, recovery, cadence, pruning ──


def test_attempt_timeout_is_allocated_from_the_remaining_budget():
    import genesis.memory.session_observer as mod

    limit = 60.0  # the attempt_timeout_s setting
    assert mod._attempt_timeout_seconds(None, limit) == limit
    assert mod._attempt_timeout_seconds(mod.MAX_PROCESSING_TIME_S, limit) == limit
    # A late batch with only seconds left: the attempt is cut at half the
    # remainder, reserving the other half for the fallback attempt and for
    # recording the cut-off provider's breaker failure.
    assert mod._attempt_timeout_seconds(8.0, limit) == 4.0
    assert mod._attempt_timeout_seconds(0.0, limit) == 0.0
    # The limit is the setting, not a constant: a shorter one is honoured.
    assert mod._attempt_timeout_seconds(mod.MAX_PROCESSING_TIME_S, 25.0) == 25.0


@pytest.mark.asyncio
async def test_a_late_batch_cut_off_still_advances_the_chain(
    sessions_root, monkeypatch
):
    """Same guarantee as the fresh-run cut-off test, but the batch starts
    with less remaining budget than one fixed per-attempt timeout: the
    attempt must be allocated from what is left, or the outer timeout
    cancels route_call before the delegate can return its timeout result
    and no breaker failure is recorded. Scaled through the REAL Router."""
    import asyncio as _asyncio

    import genesis.memory.session_observer as mod
    from genesis.routing.circuit_breaker import CircuitBreakerRegistry
    from genesis.routing.degradation import DegradationTracker
    from genesis.routing.router import Router
    from genesis.routing.types import (
        BudgetStatus,
        CallResult,
        CallSiteConfig,
        ProviderConfig,
        RoutingConfig,
    )

    site_cfg, profile = _shipped_observer_profile()
    providers = {
        name: ProviderConfig(
            name=name, provider_type="test", model_id="m",
            is_free=True, rpm_limit=None, open_duration_s=120,
        )
        for name in ("slow", "healthy")
    }
    config = RoutingConfig(
        providers=providers,
        call_sites={
            "21_session_observer": CallSiteConfig(
                id="21_session_observer", chain=["slow", "healthy"],
                retry_profile=site_cfg.retry_profile,
            )
        },
        retry_profiles={site_cfg.retry_profile: profile},
    )
    breakers = CircuitBreakerRegistry(providers, persist=False, restore_state=False)

    class _Delegate:
        def __init__(self):
            self.calls: list[str] = []

        async def call(self, provider, model_id, messages, **kwargs):
            self.calls.append(provider)
            if provider == "slow":
                timeout = kwargs.get("timeout")
                try:
                    await _asyncio.wait_for(_asyncio.sleep(30), timeout=timeout)
                except TimeoutError:
                    return CallResult(
                        success=False, status_code=408,
                        error=f"litellm call exceeded hard timeout of {timeout}s",
                    )
                return CallResult(success=False, status_code=503, error="down")
            return CallResult(
                success=True, cost_usd=0.0,
                content=json.dumps({"notes": [{
                    "title": "via fallback", "type": "discovery",
                    "narrative": "n", "files": [], "concepts": [],
                }]}),
            )

    class _CostTracker:
        db = None

        async def check_budget(self):
            return BudgetStatus.UNDER_LIMIT

        async def record(self, *args, **kwargs):
            pass

    delegate = _Delegate()
    router = Router(
        config=config, breakers=breakers, cost_tracker=_CostTracker(),
        degradation=DegradationTracker(), delegate=delegate,
    )

    f = _session_file(sessions_root, "sid-a", 3)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    # Scaled run budget far below the fixed per-attempt cap: the attempt
    # only fits (and leaves room for the fallback) if it is allocated
    # from the remaining budget instead of passed through unchanged.
    monkeypatch.setattr(mod, "MAX_PROCESSING_TIME_S", 1.0)

    result = await process_pending_observations(store=AsyncMock(), router=router)

    assert delegate.calls == ["slow", "healthy"]
    assert breakers.get("slow").consecutive_failures == 1
    assert result.observations_sent == 3
    assert result.notes_stored == 1
    assert result.errors == 0


def test_recovery_does_not_append_a_hard_linked_snapshot_to_itself(tmp_path):
    """A crash after _rename_no_replace's link but before unlinking the
    source leaves both names on one inode; merging them must not append
    the file to itself (which would double every line)."""
    import os

    original = tmp_path / "tool_observations.jsonl"
    original.write_text('{"tool": "Read"}\n')
    processing = tmp_path / "tool_observations.jsonl.processing"
    os.link(original, processing)

    _restore_processing_files([(original, processing)])

    assert original.read_text() == '{"tool": "Read"}\n'  # exactly once
    assert not processing.exists()  # only the redundant snapshot name goes


@pytest.mark.asyncio
async def test_a_deferred_session_advances_even_when_never_reached(
    sessions_root, monkeypatch
):
    """Two failing sessions end the run before the stuck one is visited;
    its deferral streak must still advance for this run."""
    import os

    import genesis.memory.session_observer as mod

    bad1 = _session_file(sessions_root, "sid-bad1", 2)
    bad2 = _session_file(sessions_root, "sid-bad2", 2, start=50)
    stuck = _session_file(sessions_root, "sid-stuck", 2, start=100)
    os.utime(bad1, (1_000_000, 1_000_000))
    os.utime(bad2, (1_000_001, 1_000_001))  # both lead the run
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [bad1, bad2, stuck])
    mod._FAILED_RUNS["sid-stuck"] = mod.STUCK_AFTER_FAILED_RUNS + 1  # deferred

    router = _router(success=False)
    await process_pending_observations(store=AsyncMock(), router=router)

    assert router.route_call.await_count == 2  # the two failures ended the run
    assert mod._FAILED_RUNS["sid-stuck"] == mod.STUCK_AFTER_FAILED_RUNS + 2
    assert len(_kept(stuck)) == 2


@pytest.mark.asyncio
async def test_an_empty_scan_prunes_failure_streaks(sessions_root, monkeypatch):
    """Removing the last stuck session's waiting files must clear its
    streak even though the run then has nothing to process."""
    import genesis.memory.session_observer as mod

    mod._FAILED_RUNS["sid-gone"] = mod.STUCK_AFTER_FAILED_RUNS
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [])

    result = await process_pending_observations(store=AsyncMock(), router=AsyncMock())

    assert result.files_processed == 0
    assert mod._FAILED_RUNS == {}
    assert mod.stuck_sessions() == {}


# ── #6118: the backlog is the observer's only retry path ──


@pytest.mark.asyncio
async def test_an_exhausted_run_writes_no_dead_letter_and_keeps_its_batch(
    sessions_root, monkeypatch, db
):
    """Every provider fails: the batch stays in the observer's backlog and
    the router writes no dead-letter row for it. Through the REAL Router and
    a real dead-letter queue, with the shipped observer profile. The same
    router is then shown to dead-letter a call that does not ask otherwise,
    so the zero is the observer's doing and not an unwired queue."""
    import genesis.memory.session_observer as mod
    from genesis.db.crud import dead_letter as dl_crud
    from genesis.routing.circuit_breaker import CircuitBreakerRegistry
    from genesis.routing.dead_letter import DeadLetterQueue
    from genesis.routing.degradation import DegradationTracker
    from genesis.routing.router import Router
    from genesis.routing.types import (
        BudgetStatus,
        CallResult,
        CallSiteConfig,
        ProviderConfig,
        RoutingConfig,
    )

    site_cfg, profile = _shipped_observer_profile()
    providers = {
        "down": ProviderConfig(
            name="down", provider_type="test", model_id="m",
            is_free=True, rpm_limit=None, open_duration_s=120,
        )
    }
    config = RoutingConfig(
        providers=providers,
        call_sites={
            "21_session_observer": CallSiteConfig(
                id="21_session_observer", chain=["down"],
                retry_profile=site_cfg.retry_profile,
            )
        },
        retry_profiles={site_cfg.retry_profile: profile},
    )

    class _Delegate:
        def __init__(self):
            self.calls = 0

        async def call(self, provider, model_id, messages, **kwargs):
            self.calls += 1
            return CallResult(success=False, status_code=503, error="down")

    class _CostTracker:
        db = None

        async def check_budget(self):
            return BudgetStatus.UNDER_LIMIT

        async def record(self, *args, **kwargs):
            pass

    delegate = _Delegate()
    router = Router(
        config=config,
        breakers=CircuitBreakerRegistry(providers, persist=False, restore_state=False),
        cost_tracker=_CostTracker(), degradation=DegradationTracker(),
        delegate=delegate, dead_letter=DeadLetterQueue(db),
    )

    f = _session_file(sessions_root, "sid-a", 3)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])

    result = await process_pending_observations(store=AsyncMock(), router=router)

    assert delegate.calls == 1 and result.errors == 1
    assert await dl_crud.count_pending(db) == 0
    assert _kept(f) == [_obs(i) for i in range(3)]

    # The queue is wired: a call that does not suppress it is dead-lettered.
    await router.route_call("21_session_observer", [{"role": "user", "content": "x"}])
    assert await dl_crud.count_pending(db) == 1


# ── #6024: the attempt limit is a setting (session_observer.attempt_timeout_s) ──


@pytest.fixture
def observer_config(tmp_path, monkeypatch):
    """Point the real settings loader at a config file this test writes."""
    import genesis.memory.session_observer_config as cfg

    path = tmp_path / "config" / "session_observer.yaml"
    path.parent.mkdir()
    monkeypatch.setattr(cfg, "_base_path", lambda: path)
    monkeypatch.setattr(cfg, "_WARNED", set())
    return path


@pytest.mark.asyncio
async def test_the_attempt_timeout_setting_reaches_the_provider_call(
    sessions_root, monkeypatch, observer_config
):
    import genesis.memory.session_observer as mod

    observer_config.write_text("attempt_timeout_s: 45\n")
    f = _session_file(sessions_root, "sid-a", 3)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    router = _router()

    await process_pending_observations(store=AsyncMock(), router=router)

    assert router.route_call.await_args.kwargs["timeout"] == 45.0


@pytest.mark.asyncio
async def test_an_invalid_attempt_timeout_uses_60_seconds_and_logs_once(
    sessions_root, monkeypatch, observer_config, caplog
):
    """A non-number is not a limit: the run uses 60 s, and the bad value is
    named in one warning however many runs read it."""
    import genesis.memory.session_observer as mod

    observer_config.write_text("attempt_timeout_s: fast\n")
    router = _router()
    with caplog.at_level("WARNING", logger="genesis.memory.session_observer_config"):
        for run in range(2):
            f = _session_file(sessions_root, f"sid-{run}", 3)
            monkeypatch.setattr(mod, "_find_observation_files", lambda f=f: [f])
            await process_pending_observations(store=AsyncMock(), router=router)

    assert [c.kwargs["timeout"] for c in router.route_call.await_args_list] == [60.0, 60.0]
    warnings = [r.getMessage() for r in caplog.records if "attempt_timeout_s" in r.getMessage()]
    assert len(warnings) == 1 and "'fast'" in warnings[0]


@pytest.mark.asyncio
async def test_a_settings_read_that_raises_does_not_stop_the_observer(
    sessions_root, monkeypatch, caplog
):
    import genesis.memory.session_observer as mod

    def _boom():
        raise RuntimeError("settings store is gone")

    monkeypatch.setattr(mod, "_load_settings", _boom)
    f = _session_file(sessions_root, "sid-a", 3)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    router = _router()

    with caplog.at_level("WARNING", logger="genesis.memory.session_observer"):
        result = await process_pending_observations(store=AsyncMock(), router=router)

    assert result.observations_sent == 3
    assert router.route_call.await_args.kwargs["timeout"] == 60.0
    assert any("settings could not be read" in r.getMessage() for r in caplog.records)
