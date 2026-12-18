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

    def test_parse_missing_title_skipped(self):
        response = '```json\n{"notes": [{"type": "bugfix"}]}\n```'
        notes = _parse_notes(response)
        assert notes == []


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

    async def route_call(*, call_site_id, messages):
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

    async def route_call(*, call_site_id, messages):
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

    async def route_call(*, call_site_id, messages):
        return malformed if "/f0.py" in messages[0]["content"] else fine

    router = AsyncMock()
    router.route_call.side_effect = route_call

    result = await process_pending_observations(store=AsyncMock(), router=router)

    assert result.observations_sent == 3  # the good session still went through
    assert _kept(bad) == [_obs(i, "sid-bad") for i in range(3)]


@pytest.mark.asyncio
async def test_a_file_that_is_not_utf8_is_left_whole_and_others_go_on(sessions_root, monkeypatch):
    import genesis.memory.session_observer as mod

    broken = sessions_root / "sid-bad"
    broken.mkdir()
    raw = broken / "tool_observations.jsonl"
    raw.write_bytes(b"\xff\xfe not utf-8\n")
    good = _session_file(sessions_root, "sid-good", 3, start=100)
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [raw, good])

    result = await process_pending_observations(store=AsyncMock(), router=_router(notes=0))

    assert raw.read_bytes() == b"\xff\xfe not utf-8\n"  # back where the hook writes
    assert result.observations_sent == 3


# ── evidence rule: completed-state claims are checked (plan rev 3, PR 2) ──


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


async def _store_one(sessions_root, monkeypatch, note, ts=1_000.0, command="gh pr view 5391",
                     output=""):
    import genesis.memory.session_observer as mod

    d = sessions_root / "sid-a"
    d.mkdir()
    f = d / "tool_observations.jsonl"
    f.write_text(json.dumps({"tool_name": "Bash", "key_info": {"command": command},
                             "output_summary": output, "ts": ts, "session_id": "sid-a"}) + "\n")
    monkeypatch.setattr(mod, "_find_observation_files", lambda: [f])
    store = AsyncMock()
    await process_pending_observations(store=store, router=_note_router(note))
    return store.store.await_args.kwargs


def _claim(pr=5391, action="merged", repo=None):
    return {"pr": pr, "repo": repo, "action": action}


def _merge_note(outcome="completed", claims=None):
    return {"title": "Merged PR #5391", "type": "feature", "outcome": outcome,
            "claims": [_claim()] if claims is None else claims,
            "narrative": "PR #5391 was merged.", "files": [], "concepts": []}


_MERGE = "gh pr merge 5391 --squash --admin"


@pytest.mark.asyncio
async def test_a_merge_claim_without_a_merge_command_is_observed_without_asking(
    sessions_root, monkeypatch
):
    calls = _gh(monkeypatch, lambda n: (True, "{}"))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note())  # batch only read the PR
    assert calls == []
    assert "outcome:observed" in kw["tags"]
    assert kw["content"].startswith("[feature] [unconfirmed] Merged PR #5391")


@pytest.mark.asyncio
async def test_the_forge_is_asked_with_the_real_command_and_owner_repo(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, lambda n: (True, json.dumps({"state": "MERGED",
                                                          "mergedAt": "1970-01-01T00:10:00Z"})))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), command=_MERGE)
    assert calls[0][:4] == ("gh", "pr", "view", "5391")
    assert calls[0][calls[0].index("--repo") + 1] == "owner/repo"
    assert "outcome:completed" in kw["tags"]
    assert kw["content"].startswith("[feature] Merged PR #5391")


@pytest.mark.asyncio
async def test_a_merge_command_naming_another_repo_is_checked_there(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, lambda n: (True, json.dumps({"mergedAt": "1970-01-01T00:10:00Z"})))
    await _store_one(sessions_root, monkeypatch, _merge_note(claims=[_claim(repo="other/voice")]),
                     command="gh pr merge 5391 --repo other/voice --squash")
    assert calls[0][calls[0].index("--repo") + 1] == "other/voice"


@pytest.mark.asyncio
async def test_a_merge_the_forge_does_not_confirm_is_unconfirmed(sessions_root, monkeypatch):
    _gh(monkeypatch, lambda n: (True, json.dumps({"state": "OPEN", "mergedAt": None})))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), command=_MERGE)
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" in kw["content"]


@pytest.mark.asyncio
async def test_a_merge_well_after_the_batch_ended_does_not_count(sessions_root, monkeypatch):
    # merged at t=1,800 s; the batch ended at t=1,000 s (slack 120 s)
    _gh(monkeypatch, lambda n: (True, json.dumps({"mergedAt": "1970-01-01T00:30:00Z"})))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), ts=1_000.0, command=_MERGE)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_an_unreachable_forge_stores_the_weaker_claim(sessions_root, monkeypatch):
    _gh(monkeypatch, lambda n: (False, ""))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), command=_MERGE)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_note_without_a_pr_state_claim_is_not_checked(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, lambda n: (False, ""))
    note = {"title": "Edited core.py", "type": "bugfix", "outcome": "completed",
            "narrative": "Over-fetch when filters are active.", "files": [], "concepts": []}
    kw = await _store_one(sessions_root, monkeypatch, note, command=_MERGE)
    assert calls == []
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
async def test_missing_outcome_is_stored_as_observed(sessions_root, monkeypatch):
    _gh(monkeypatch, lambda n: (False, ""))
    note = {"title": "Ran the deploy", "type": "configuration", "narrative": "n",
            "files": [], "concepts": []}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" not in kw["content"]


@pytest.mark.asyncio
async def test_an_attempted_note_says_so_after_its_type(sessions_root, monkeypatch):
    _gh(monkeypatch, lambda n: (False, ""))
    note = {"title": "Deploy failed", "type": "configuration", "outcome": "attempted",
            "narrative": "n", "files": [], "concepts": []}
    kw = await _store_one(sessions_root, monkeypatch, note)
    assert kw["content"].startswith("[configuration] [attempted] Deploy failed")
    assert "outcome:attempted" in kw["tags"]


def test_the_prompt_states_the_evidence_rule():
    from genesis.memory.session_observer import OBSERVER_PROMPT

    assert "Evidence rule" in OBSERVER_PROMPT and '"outcome"' in OBSERVER_PROMPT


# ── round 1: every claimed pull request, its own verb, its own command ──


def _merged_at(iso="1970-01-01T00:10:00Z"):
    return lambda n: (True, json.dumps({"state": "MERGED", "mergedAt": iso, "closedAt": iso}))


@pytest.mark.asyncio
async def test_a_second_claimed_pr_without_its_command_downgrades_the_note(
    sessions_root, monkeypatch
):
    _gh(monkeypatch, _merged_at())
    note = _merge_note(claims=[_claim(5391), _claim(5392)])
    kw = await _store_one(sessions_root, monkeypatch, note, command=_MERGE)
    assert "outcome:observed" in kw["tags"]
    assert "[unconfirmed]" in kw["content"]


@pytest.mark.asyncio
async def test_a_close_claim_needs_a_close_command_not_a_merge(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, _merged_at())
    note = {"title": "Closed PR #5391", "type": "feature", "outcome": "completed",
            "claims": [_claim(action="closed")], "narrative": "n", "files": [], "concepts": []}
    kw = await _store_one(sessions_root, monkeypatch, note, command=_MERGE)
    assert calls == []
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_spelled_out_pull_request_claim_is_checked(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, _merged_at())
    note = {"title": "Merged pull request 5391", "type": "feature", "outcome": "completed",
            "narrative": "n", "files": [], "concepts": []}
    kw = await _store_one(sessions_root, monkeypatch, note)  # the batch only read it
    assert calls == []
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_pr_claim_with_no_number_is_not_kept_as_completed(sessions_root, monkeypatch):
    _gh(monkeypatch, _merged_at())
    note = {"title": "Merged the PR", "type": "feature", "outcome": "completed",
            "narrative": "n", "files": [], "concepts": []}
    kw = await _store_one(sessions_root, monkeypatch, note, command=_MERGE)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_closed_issue_is_not_a_pull_request_claim(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, _merged_at())
    note = {"title": "Closed issue #40 after the fix", "type": "bugfix", "outcome": "completed",
            "narrative": "n", "files": [], "concepts": []}
    kw = await _store_one(sessions_root, monkeypatch, note, command="gh issue close 40")
    assert calls == []
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
async def test_options_before_the_pr_number_are_read(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, _merged_at())
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(),
                          command="gh pr merge --admin --subject 'v2 1' 5391")
    assert calls[0][:4] == ("gh", "pr", "view", "5391")
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_repo_flag_belongs_only_to_its_own_command(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, _merged_at())
    await _store_one(sessions_root, monkeypatch, _merge_note(),
                     command="gh pr merge 41 --repo other/voice && gh pr merge 5391")
    assert calls[0][calls[0].index("--repo") + 1] == "owner/repo"


@pytest.mark.asyncio
async def test_a_pr_merged_before_the_command_could_start_does_not_count(
    sessions_root, monkeypatch
):
    # merged at t=0; the merge command was recorded at t=1,000 s and ran at most 600 s
    _gh(monkeypatch, _merged_at("1970-01-01T00:00:00Z"))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), ts=1_000.0, command=_MERGE)
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_no_run_budget_left_stores_observed_without_asking(monkeypatch):
    import time

    from genesis.memory.session_observer import SessionNote, _checked_outcome

    calls = _gh(monkeypatch, _merged_at())
    note = SessionNote(title="Merged PR #5391", note_type="feature", narrative="n",
                       outcome="completed", claims=[(5391, None, "merged")])
    obs = [{"tool_name": "Bash", "key_info": {"command": _MERGE}, "ts": 1_000.0}]
    assert await _checked_outcome(note, obs, time.monotonic() - 1) == "observed"
    assert calls == []
    assert await _checked_outcome(note, obs, time.monotonic() + 60) == "completed"
    assert len(calls) == 1  # asked once the budget allowed it


# ── round 2: the model lists its claims; each is checked on its own ──


def _forge(merged=None, closed=None):
    return lambda n: (True, json.dumps({"mergedAt": merged, "closedAt": closed}))


_IN_WINDOW = "1970-01-01T00:16:00Z"  # 960 s; the command was recorded at 1,000 s


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [[_claim()], []])
async def test_a_merge_claim_is_not_kept_by_a_close(sessions_root, monkeypatch, claims):
    # listed, or only in the prose: "closing the loop" must not let the close stand for a merge
    _gh(monkeypatch, _forge(closed=_IN_WINDOW))
    note = _merge_note(claims=claims) | {"title": "Merged PR #5391, closing the loop",
                                         "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note, command="gh pr close 5391")
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_each_claim_needs_its_own_action(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(closed=_IN_WINDOW))
    note = _merge_note(claims=[_claim(1), _claim(2, "closed")]) | {
        "title": "Merged PR #1 and closed PR #2", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note,
                          command="gh pr close 1 && gh pr close 2")
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "gh pr comment 7 --body-file - <<EOF\ngh pr merge 5391\nEOF",
    "true # ; gh pr merge 5391",
    'gh pr comment 5 --body "do:\ngh pr merge 5391 now"',
])
async def test_text_that_is_not_run_is_not_a_command(sessions_root, monkeypatch, command):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), command=command)
    assert calls == []
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_command_after_a_heredoc_or_comment_line_is_read(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    command = "cat <<'EOF' > f\nx\nEOF\n# then merge\ngh pr merge 5391 --squash"
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), command=command)
    assert "outcome:completed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_command_that_says_already_merged_is_not_the_evidence(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    output = json.dumps({"stdout": "", "stderr": "! Pull request #5391 was already merged"})
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(), command=_MERGE, output=output)
    assert calls == []
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_confirmed_claim_in_its_own_repo_is_kept(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW, closed=_IN_WINDOW))
    note = _merge_note(claims=[_claim(repo="other/voice")])
    kw = await _store_one(sessions_root, monkeypatch, note,
                          command="gh pr merge https://github.com/other/voice/pull/5391 -R a/b")
    assert calls[0][calls[0].index("--repo") + 1] == "other/voice"  # the URL's repo wins
    assert "outcome:completed" in kw["tags"]
    assert kw["content"].startswith("[feature] Merged PR #5391")


@pytest.mark.asyncio
async def test_a_claim_on_another_repo_is_not_kept_by_a_merge_here(sessions_root, monkeypatch):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    note = _merge_note(claims=[_claim(repo="other/voice")])
    kw = await _store_one(sessions_root, monkeypatch, note, command=_MERGE)
    assert calls == []
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
async def test_a_close_claim_on_a_merged_pr_is_not_kept(sessions_root, monkeypatch):
    _gh(monkeypatch, _forge(merged=_IN_WINDOW, closed=_IN_WINDOW))
    note = _merge_note(claims=[_claim(action="closed")]) | {"title": "Closed PR #5391", "narrative": "n"}
    kw = await _store_one(sessions_root, monkeypatch, note, command="gh pr close 5391")
    assert "outcome:observed" in kw["tags"]


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [
    [{"pr": "5391", "repo": None, "action": "merged"}],
    [{"pr": True, "repo": None, "action": "merged"}],
    [{"pr": 5391, "repo": None, "action": "merge"}],
    [{"pr": 5391, "repo": "not a repo", "action": "merged"}],
    [5391],
    {"pr": 5391, "action": "merged"},
])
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
    note = {"title": "Fixed merge conflict in PR #5391", "type": "bugfix", "outcome": "completed",
            "claims": [], "narrative": "Rebased onto main; the tests shown passed.",
            "files": [], "concepts": []}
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
async def test_a_null_repo_claim_is_not_kept_by_a_merge_in_another_repo(
    sessions_root, monkeypatch
):
    calls = _gh(monkeypatch, _forge(merged=_IN_WINDOW))
    kw = await _store_one(sessions_root, monkeypatch, _merge_note(),
                          command="gh pr merge 5391 --repo other/voice")
    assert calls == []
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
async def test_an_undecodable_stale_snapshot_does_not_stop_other_sessions(sessions_root):
    """Stale recovery appends a stranded file into a recreated hook file as
    bytes: one that is not UTF-8 is moved whole and the run goes on."""
    import os
    import time

    bad = _session_file(sessions_root, "sid-a", 1)
    stranded = bad.with_name("tool_observations.jsonl.processing")
    stranded.write_bytes(b"\xff\xfe not utf-8\n")
    old = time.time() - 2 * 3600
    os.utime(stranded, (old, old))
    _session_file(sessions_root, "sid-b", 3)

    result = await process_pending_observations(store=AsyncMock(), router=_router(notes=0))

    assert result.observations_sent == 3  # sid-b went through
    assert b"\xff\xfe not utf-8\n" in bad.read_bytes()  # moved whole, not lost
    assert not stranded.exists()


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

    async def route_call(*, call_site_id, messages):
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
