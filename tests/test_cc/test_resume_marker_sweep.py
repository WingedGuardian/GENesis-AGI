"""The /resume done-marker's morning sweep: candidacy, the rejudge cache, liveness,
modes, the writer and the strip backstop. Every transcript here is synthetic."""

from __future__ import annotations

import fcntl
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite
import pytest

from genesis.cc.resume_marker import config, judges, sweep
from genesis.db.crud import resume_marks
from genesis.db.schema import create_all_tables

NOW = datetime(2026, 12, 2, 11, 0, tzinfo=UTC)
OLD = (NOW - timedelta(hours=30)).isoformat().replace("+00:00", "Z")
OLD_NS = int((NOW - timedelta(days=40)).timestamp()) * 10**9
SID = "00000000-0000-4000-8000-0000000000"


def entries(*, entrypoint="cli", ts=OLD, extra=()):
    return [
        {"type": "mode", "mode": "normal", "sessionId": "x"},
        {
            "type": "user",
            "entrypoint": entrypoint,
            "timestamp": ts,
            "promptSource": "typed",
            "message": {"role": "user", "content": "fix the flaky test"},
        },
        {
            "type": "assistant",
            "timestamp": ts,
            "message": {"content": [{"type": "text", "text": "Fixed and merged."}]},
        },
        {"type": "ai-title", "aiTitle": "Flaky test fix", "sessionId": "x"},
        *extra,
    ]


def write(folder: Path, sid: str, rows) -> Path:
    path = folder / f"{sid}.jsonl"
    path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
    return path


class Router:
    """Stands in for the classifier's headless transport (``judges._call``)."""

    def __init__(self, judge="DONE", audit="CONFIRM", fail=False):
        self.calls, self.judge, self.audit, self.fail = [], judge, audit, fail

    async def __call__(self, site, model, prompt, parser):
        self.calls.append(site)
        if self.fail:
            return None, None, "call failed: down"
        body = (
            {"verdict": self.audit, "reason": "ok"}
            if site == "resume_done_auditor"
            else {"verdict": self.judge, "confidence": "high", "reason": "ok"}
        )
        return parser(json.dumps(body)), "m", ""


@pytest.fixture
async def db(tmp_path):
    conn = await aiosqlite.connect(str(tmp_path / "g.db"))
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    yield conn
    await conn.close()


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "projects"
    path.mkdir()
    return path


@pytest.fixture
def settings(tmp_path):
    path = tmp_path / "settings.json"
    hook = {"type": "command", "command": "genesis-hook hooks/resume_mark_strip.py"}
    path.write_text(json.dumps({"hooks": {"SessionEnd": [{"hooks": [hook]}]}}))
    return path


@pytest.fixture(autouse=True)
def _config(monkeypatch):
    monkeypatch.setattr(config, "load_config", lambda: dict(config.DEFAULTS))
    monkeypatch.setattr(sweep, "claude_pid_dead", lambda pid, row: True)


async def sweep_run(db, router, folder, settings, mode="live", now=NOW):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(judges, "_call", router)
        return await sweep.run_sweep(db, mode=mode, folder=folder, now=now, settings_path=settings)


# ── candidacy ────────────────────────────────────────────────────────────────


async def test_each_skip_reason(db, folder, settings):
    write(folder, "wt-stub", entries())
    write(folder, SID + "01", entries(entrypoint="sdk-cli"))
    write(folder, SID + "02", entries(extra=[{"type": "agent-name", "agentName": "n"}]))
    write(folder, SID + "03", entries(extra=[{"type": "custom-title", "customTitle": "✓ t"}]))
    write(folder, SID + "04", entries(ts=(NOW - timedelta(hours=23)).isoformat()))
    write(folder, SID + "05", entries())
    await db.execute(
        "INSERT INTO session_heartbeats (cc_session_id, updated_at) VALUES (?, ?)",
        (SID + "05", NOW.isoformat()),
    )
    router = Router()
    summary = await sweep_run(db, router, folder, settings)
    assert dict(summary["skipped"]) == {
        "wt_stub": 1,
        "not_cli": 1,
        "agent_named": 1,
        "marked": 1,
        "recent": 1,
        "live": 1,
    }
    assert summary["judged"] == 0 and router.calls == []


async def test_a_pid_not_provably_dead_is_live(db, monkeypatch):
    await db.execute(
        "INSERT INTO cc_sessions (id, session_type, model, status, started_at, "
        "last_activity_at, cc_session_id, pid) VALUES ('r', 'foreground', 'm', 'active', "
        "'2026-11-01', '2026-11-01', 's', 4242)"
    )
    assert not await sweep.is_live(db, "s", now=NOW)  # autouse: pid dead
    monkeypatch.setattr(sweep, "claude_pid_dead", lambda pid, row: False)
    assert await sweep.is_live(db, "s", now=NOW)

    def boom(pid, row):
        raise OSError("proc")

    monkeypatch.setattr(sweep, "claude_pid_dead", boom)
    assert await sweep.is_live(db, "s", now=NOW)  # an error fails open: live
    assert not await sweep.is_live(db, "no-row", now=NOW)  # no pid recorded: not live


# ── judging, the cache and modes ─────────────────────────────────────────────


async def test_dry_judges_and_stores_but_never_writes(db, folder, settings):
    path = write(folder, SID + "10", entries())
    before = path.read_bytes()
    summary = await sweep_run(db, Router(), folder, settings, mode="dry")
    assert summary["verdicts"]["MARK"] == 1 and summary["writes"]["would_mark"] == 1
    assert path.read_bytes() == before
    row = await resume_marks.get(db, SID + "10")
    assert row["verdict"] == "MARK" and row["marked_at"] is None
    assert row["prompt_hash"] == sweep.prompt_hash()
    assert summary["est_cost_usd"] == pytest.approx(2 * sweep.JUDGE_CALL_USD + sweep.AUDIT_CALL_USD)


async def test_unchanged_sessions_are_not_rejudged_until_a_prompt_changes(
    db, folder, settings, monkeypatch
):
    write(folder, SID + "11", entries())
    await sweep_run(db, Router(judge="NOT_DONE"), folder, settings)
    router = Router()
    summary = await sweep_run(db, router, folder, settings)
    assert summary["skipped"]["cached"] == 1 and router.calls == []
    monkeypatch.setattr(sweep, "prompt_hash", lambda: "edited")
    summary = await sweep_run(db, router, folder, settings)
    assert summary["judged"] == 1 and router.calls


async def test_only_sessions_to_judge_get_a_full_read_and_the_rest_wait(
    db, folder, settings, monkeypatch
):
    write(folder, SID + "15", entries(extra=[{"type": "agent-name", "agentName": "n"}]))
    write(folder, SID + "16", entries())
    write(folder, SID + "17", entries())
    monkeypatch.setattr(config, "load_config", lambda: {**config.DEFAULTS, "max_judged_per_run": 1})
    monkeypatch.setattr(sweep, "scan_key", lambda name, now: name)  # this test needs name order
    summary = await sweep_run(db, Router(judge="NOT_DONE"), folder, settings)
    assert summary["skipped"]["agent_named"] == 1 and summary["deferred"] == 1
    assert (await resume_marks.get(db, SID + "15"))["veto"] == "named"
    full_reads = []
    real = sweep.read_facts
    monkeypatch.setattr(
        sweep, "read_facts", lambda p, full=True: full_reads.append(full) or real(p, full=full)
    )
    summary = await sweep_run(db, Router(judge="NOT_DONE"), folder, settings)
    assert summary["skipped"]["cached"] == 2 and summary["judged"] == 1
    assert full_reads.count(True) == 1  # only the deferred session was read in full


async def test_a_failed_judgement_is_not_stored(db, folder, settings):
    write(folder, SID + "12", entries())
    summary = await sweep_run(db, Router(fail=True), folder, settings)
    assert summary["failed"] == 1
    assert await resume_marks.get(db, SID + "12") is None


async def test_live_refuses_without_the_strip_hook(db, folder, tmp_path):
    path = write(folder, SID + "13", entries())
    bare = tmp_path / "bare.json"
    bare.write_text(json.dumps({"hooks": {"SessionEnd": []}}))
    router = Router()
    summary = await sweep_run(db, router, folder, bare)
    assert summary["status"].startswith("refused") and router.calls == []
    assert "✓" not in path.read_text()


async def test_off_does_nothing(db, folder, settings):
    write(folder, SID + "14", entries())
    summary = await sweep_run(db, Router(), folder, settings, mode="off")
    assert summary["status"] == "off" and not summary["skipped"]


# ── the writer ───────────────────────────────────────────────────────────────


async def test_live_appends_exactly_one_title_line(db, folder, settings):
    path = write(folder, SID + "20", entries())
    before = path.read_bytes()
    summary = await sweep_run(db, Router(), folder, settings)
    assert summary["marked"] == 1
    after = path.read_bytes()
    assert after.startswith(before)
    added = after[len(before) :].decode()
    assert added == sweep.strip_hook().title_line("✓ Flaky test fix", SID + "20")
    assert (await resume_marks.get(db, SID + "20"))["marked_at"]
    again = await sweep_run(db, Router(), folder, settings)
    assert again["skipped"]["marked"] == 1 and path.read_bytes() == after


def set_times(path: Path, ns: int) -> None:
    os.utime(path, ns=(ns, ns))


async def test_live_mark_keeps_the_transcript_mtime(db, folder, settings):
    # The /resume picker loads its first page by mtime (#5591).
    path = write(folder, SID + "23", entries())
    set_times(path, OLD_NS)
    summary = await sweep_run(db, Router(), folder, settings)
    assert summary["marked"] == 1
    assert path.read_text().count("✓ Flaky test fix") == 1
    assert path.stat().st_mtime_ns == OLD_NS


def test_times_stay_bumped_when_another_writer_appended_too(folder):
    path = write(folder, SID + "24", entries())
    set_times(path, OLD_NS)
    title = sweep.strip_hook().title_line("✓ Flaky test fix", SID + "24")
    resumed = json.dumps({"type": "user", "timestamp": NOW.isoformat()}) + "\n"
    sweep.keeping_times(path, sweep.append_line, path, title + resumed)
    assert path.stat().st_mtime_ns != OLD_NS


def test_a_write_that_added_nothing_restores_nothing(folder, monkeypatch):
    path = write(folder, SID + "25", entries())
    calls = []
    monkeypatch.setattr(sweep.os, "utime", lambda *a, **k: calls.append(a))
    assert sweep.keeping_times(path, lambda: False) is False
    assert calls == []


def test_a_title_someone_else_added_while_strip_wrote_nothing_keeps_its_mtime(folder):
    path = write(folder, SID + "27", entries())
    set_times(path, OLD_NS)
    renamed = sweep.strip_hook().title_line("Renamed meanwhile", SID + "27")

    def strip_found_nothing():
        sweep.append_line(path, renamed)  # Claude Code's /rename lands during the scan
        return False

    assert sweep.keeping_times(path, strip_found_nothing) is False
    assert path.stat().st_mtime_ns != OLD_NS


def test_an_append_racing_the_restore_keeps_a_current_mtime(folder, monkeypatch):
    path = write(folder, SID + "28", entries())
    set_times(path, OLD_NS)
    resumed = json.dumps({"type": "user", "timestamp": NOW.isoformat()}) + "\n"
    real_utime = os.utime

    def utime_after_a_resume(target, *args, **kwargs):
        if kwargs.get("ns") == (OLD_NS, OLD_NS):  # Claude Code lands just before the restore
            with Path(target).open("a") as handle:
                handle.write(resumed)
        real_utime(target, *args, **kwargs)

    monkeypatch.setattr(sweep.os, "utime", utime_after_a_resume)
    title = sweep.strip_hook().title_line("✓ Flaky test fix", SID + "28")
    sweep.keeping_times(path, sweep.append_line, path, title)
    assert path.read_text().endswith(resumed)
    assert path.stat().st_mtime_ns != OLD_NS


def test_a_failed_restore_does_not_fail_the_write(folder, monkeypatch):
    path = write(folder, SID + "26", entries())

    def refuse(*args, **kwargs):
        raise PermissionError("not the owner")

    monkeypatch.setattr(sweep.os, "utime", refuse)
    title = sweep.strip_hook().title_line("✓ Flaky test fix", SID + "26")
    sweep.keeping_times(path, sweep.append_line, path, title)
    assert path.read_text().endswith(title)


def test_keeping_times_holds_the_transcript_lock_during_the_write(folder):
    # A second process's keeping_times must block until the stat/write/restore
    # sequence finishes; a non-blocking flock from another fd proves the lock
    # is held on the transcript itself while the write runs, and free after.
    path = write(folder, SID + "29", entries())
    set_times(path, OLD_NS)
    title = sweep.strip_hook().title_line("✓ Flaky test fix", SID + "29")
    seen = {}

    def write_and_probe():
        probe = os.open(path, os.O_RDWR)
        try:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                seen["locked_during_write"] = True
            else:
                seen["locked_during_write"] = False
                fcntl.flock(probe, fcntl.LOCK_UN)
        finally:
            os.close(probe)
        sweep.append_line(path, title)

    sweep.keeping_times(path, write_and_probe)
    assert seen["locked_during_write"] is True
    assert path.stat().st_mtime_ns == OLD_NS
    probe = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released: must not raise
    finally:
        fcntl.flock(probe, fcntl.LOCK_UN)
        os.close(probe)


async def test_writer_skips_a_transcript_that_changed_after_judging(db, folder):
    path = write(folder, SID + "21", entries())
    facts = sweep.read_facts(path)
    judged = {"size_at_judge": facts.size, "last_entry_ts_at_judge": facts.last_entry_ts}
    with path.open("a") as fh:
        fh.write(json.dumps({"type": "user", "timestamp": NOW.isoformat()}) + "\n")
    grown = path.read_bytes()
    assert await sweep.write_mark(db, path, SID + "21", judged, now=NOW) == "changed"
    assert path.read_bytes() == grown


async def test_a_dry_mark_is_written_once_live_without_rejudging(db, folder, settings):
    path = write(folder, SID + "22", entries())
    await sweep_run(db, Router(), folder, settings, mode="dry")
    router = Router()
    summary = await sweep_run(db, router, folder, settings)
    assert router.calls == [] and summary["marked"] == 1
    assert path.read_text().count("✓ Flaky test fix") == 1


# ── strip backstop and retirement ────────────────────────────────────────────


async def test_backstop_strips_a_marked_session_the_owner_came_back_to(db, folder, settings):
    sid = SID + "30"
    resumed = {
        "type": "user",
        "timestamp": NOW.isoformat(),
        "promptSource": "typed",
        "message": {"role": "user", "content": "one more thing"},
    }
    mark = {"type": "custom-title", "customTitle": "✓ Flaky test fix", "sessionId": sid}
    path = write(folder, sid, entries(extra=[mark, resumed, mark]))
    await resume_marks.upsert_verdict(
        db, session_id=sid, verdict="MARK", size_at_judge=1, last_entry_ts_at_judge=OLD
    )
    await resume_marks.mark(db, sid)
    set_times(path, OLD_NS)
    summary = await sweep_run(db, Router(), folder, settings)
    assert summary["stripped"] == 1
    assert path.read_text().splitlines()[-1] == sweep.strip_hook().title_line(
        "Flaky test fix", sid
    ).rstrip("\n")
    assert (await resume_marks.get(db, sid))["stripped_seen_at"]
    assert path.stat().st_mtime_ns == OLD_NS


async def test_retires_rows_for_gone_transcripts_but_never_on_an_empty_folder(db, folder, settings):
    for sid in ("gone", SID + "40"):
        await resume_marks.upsert_verdict(
            db, session_id=sid, verdict="VETO", size_at_judge=1, last_entry_ts_at_judge=None
        )
    summary = await sweep_run(db, Router(), folder, settings)  # empty folder
    assert summary["retired"] == 0 and await resume_marks.get(db, "gone")
    write(folder, SID + "40", entries(entrypoint="sdk-cli"))
    summary = await sweep_run(db, Router(), folder, settings)
    assert summary["retired"] == 1 and await resume_marks.get(db, "gone") is None
    assert await resume_marks.get(db, SID + "40")


# ── config ───────────────────────────────────────────────────────────────────


def test_mode_degrades_and_the_kill_switch_wins(monkeypatch):
    assert config.effective_mode({"mode": False}) == "off"
    assert config.effective_mode({"mode": "loud"}) == "dry"
    assert config.effective_mode({"mode": "live"}) == "live"
    monkeypatch.setenv(config.ENV_KILL_SWITCH, "1")
    assert config.effective_mode({"mode": "live"}) == "off"
    assert config.knob_int({"concurrency": 9}, "concurrency") == 2
    assert config.knob_int({"idle_hours": "x"}, "idle_hours") == 24


def test_the_repo_settings_wire_the_strip_hook_and_the_yaml_ships_off():
    import yaml

    assert config.strip_hook_wired()
    shipped = yaml.safe_load(config._base_path().read_text())
    assert config.effective_mode(shipped) == "off"
    assert config.effective_mode(dict(config.DEFAULTS)) == "off"


async def test_each_stage_that_ran_is_recorded_for_the_monitor_without_its_reason(
    db, folder, settings
):
    write(folder, SID + "01", entries())
    await sweep_run(db, Router(), folder, settings, mode="dry")
    write(folder, SID + "02", entries())
    await sweep_run(db, Router(judge="NOT_DONE"), folder, settings, mode="dry")
    cur = await db.execute(
        "SELECT call_site_id, model_id, response_text, success FROM call_site_last_run "
        "WHERE call_site_id LIKE 'resume_done_%' ORDER BY call_site_id"
    )
    rows = [tuple(r) for r in await cur.fetchall()]
    assert rows == [
        ("resume_done_auditor", "m", "verdict=CONFIRM", 1),
        ("resume_done_judge_a", "m", "verdict=NOT_DONE", 1),
        ("resume_done_judge_b", "m", "verdict=NOT_DONE", 1),
    ]


async def test_a_mark_judged_again_after_a_strip_is_written_again(db, folder, settings):
    # One mark older than the verdict (stripped, then judged MARK again), one newer.
    for n, marked in enumerate(("2026-12-01T00:00:00+00:00", "2026-12-02T09:00:00+00:00")):
        sid = SID + f"5{n}"
        path = write(folder, sid, entries())
        facts = sweep.read_facts(path)
        await resume_marks.upsert_verdict(
            db, session_id=sid, verdict="MARK", size_at_judge=facts.size,
            last_entry_ts_at_judge=facts.last_entry_ts, prompt_hash=sweep.prompt_hash(),
            context_hash=sweep.context_hash(await sweep.session_context(db, sid)),
            judged_at="2026-12-02T06:00:00+00:00",
        )  # fmt: skip
        await resume_marks.mark(db, sid, marked_at=marked)
    router = Router()
    summary = await sweep_run(db, router, folder, settings)
    assert router.calls == [] and summary["marked"] == 1  # only the mark older than the verdict
    assert "✓" in (folder / f"{SID}50.jsonl").read_text()
    assert "✓" not in (folder / f"{SID}51.jsonl").read_text()


async def test_a_mark_written_but_never_recorded_is_recorded(db, folder, settings):
    sid = SID + "60"
    mark = {"type": "custom-title", "customTitle": "✓ Flaky test fix", "sessionId": sid}
    write(folder, sid, entries(extra=[mark]))
    await resume_marks.upsert_verdict(
        db, session_id=sid, verdict="MARK", size_at_judge=1, last_entry_ts_at_judge=OLD
    )
    await sweep_run(db, Router(), folder, settings, mode="dry")
    assert (await resume_marks.get(db, sid))["marked_at"]


def test_the_quick_read_stops_at_the_entrypoint():
    rows = entries()
    rows[1] = {**rows[1], "promptSource": None, "message": {"content": [{"type": "tool_result"}]}}
    rows.insert(2, {"type": "user", "promptSource": "typed", "message": {"content": "later"}})
    data = "".join(json.dumps(r) + "\n" for r in rows).encode()
    assert sweep._head(data, need_prompt=False) == ("cli", None)
    assert sweep._head(data)[0] == "cli"


async def _open_row(db, sid, status="open"):
    await db.execute(
        "INSERT INTO session_ledger (id, session_id, text, status, created_at, updated_at) "
        "VALUES (?, ?, 'merge the PR', ?, ?, ?)",
        (f"r-{sid}", sid, status, OLD, OLD),
    )
    await db.commit()


async def test_a_cached_mark_is_judged_again_when_the_ledger_reopens(db, folder, settings):
    sid = SID + "70"
    path = write(folder, sid, entries())
    await sweep_run(db, Router(), folder, settings, mode="dry")
    assert (await resume_marks.get(db, sid))["verdict"] == "MARK"
    # Another session opens a row; the transcript is unchanged. The judges see it.
    await _open_row(db, sid)
    router = Router(judge="NOT_DONE")
    summary = await sweep_run(db, router, folder, settings)
    assert router.calls and summary["marked"] == 0 and "✓" not in path.read_text()
    row = await resume_marks.get(db, sid)
    assert row["verdict"] == "NOT_DONE" and row["veto"] is None  # weighed, not vetoed
    await db.execute("UPDATE session_ledger SET status = 'done' WHERE session_id = ?", (sid,))
    await db.commit()
    summary = await sweep_run(db, Router(), folder, settings)  # closed: judged again, not cached
    assert summary["marked"] == 1 and "✓" in path.read_text()


async def test_write_mark_refuses_when_the_ledger_changed_since_judging(db, folder):
    sid = SID + "71"
    path = write(folder, sid, entries())
    facts = sweep.read_facts(path)
    judged = {"size_at_judge": facts.size, "last_entry_ts_at_judge": facts.last_entry_ts}
    await resume_marks.upsert_verdict(
        db, session_id=sid, verdict="MARK", prompt_hash=sweep.prompt_hash(),
        context_hash=sweep.context_hash(await sweep.session_context(db, sid)), **judged,
    )  # fmt: skip
    await _open_row(db, sid, status="in_progress")
    before = path.read_bytes()
    assert await sweep.write_mark(db, path, sid, judged, now=NOW) == "context_changed"
    assert path.read_bytes() == before


class _FailsOn(Router):
    """A transport whose calls fail for one session's transcript and answer for the rest."""

    def __init__(self, marker):
        super().__init__(judge="NOT_DONE")
        self.marker = marker

    async def __call__(self, site, model, prompt, parser):
        if self.marker in prompt:
            self.calls.append(site)
            return None, None, "call failed: always"
        return await super().__call__(site, model, prompt, parser)


async def test_a_session_that_always_fails_cannot_starve_the_rest(
    db, folder, settings, monkeypatch
):
    bad, good = SID + "80", SID + "81"
    rows = entries()
    rows[1] = {**rows[1], "message": {"role": "user", "content": "ALWAYS-FAILS"}}
    write(folder, bad, rows)
    write(folder, good, entries())
    monkeypatch.setattr(config, "load_config", lambda: {**config.DEFAULTS, "max_judged_per_run": 1})
    # Find a day on which the bad session sorts first, and a later one on which it does not.
    days = [NOW + timedelta(days=n) for n in range(30)]
    first_bad = next(
        d for d in days if sweep.scan_key(bad + ".jsonl", d) < sweep.scan_key(good + ".jsonl", d)
    )
    later_good = next(
        d
        for d in days
        if d > first_bad and sweep.scan_key(good + ".jsonl", d) < sweep.scan_key(bad + ".jsonl", d)
    )
    summary = await sweep_run(
        db, _FailsOn("ALWAYS-FAILS"), folder, settings, mode="dry", now=first_bad
    )
    assert (
        summary["failed"] == 1
        and summary["deferred"] == 1
        and await resume_marks.get(db, good) is None
    )
    summary = await sweep_run(
        db, _FailsOn("ALWAYS-FAILS"), folder, settings, mode="dry", now=later_good
    )
    assert (await resume_marks.get(db, good))[
        "verdict"
    ] == "NOT_DONE"  # reached despite the failure
    assert await resume_marks.get(db, bad) is None  # FAILED stays unstored and retryable
async def test_a_session_whose_open_row_is_handed_off_can_be_marked(db, folder, settings):
    # The judges weigh rows: one that tracks work another session owns does not
    # keep a finished session unmarked (with both judges DONE/high and a CONFIRM).
    sid = SID + "72"
    path = write(folder, sid, entries())
    await db.execute(
        "INSERT INTO session_ledger (id, session_id, text, status, created_at, updated_at) "
        "VALUES (?, ?, 'The closing session drives PR 123 to merge', 'open', ?, ?)",
        (f"r-{sid}", sid, OLD, OLD),
    )
    await db.commit()
    router = Router()
    summary = await sweep_run(db, router, folder, settings)
    assert router.calls and summary["marked"] == 1 and "✓" in path.read_text()


async def test_no_title_in_the_quick_read_does_not_count_as_a_strip(db, folder, settings):
    # A marked row whose transcript shows no title in the quick read's tail proves
    # nothing about a strip, so stripped_seen_at stays empty.
    sid = SID + "73"
    write(folder, sid, entries())
    await resume_marks.upsert_verdict(
        db, session_id=sid, verdict="MARK", size_at_judge=1, last_entry_ts_at_judge=OLD
    )
    await resume_marks.mark(db, sid)
    await sweep_run(db, Router(), folder, settings, mode="dry")
    assert (await resume_marks.get(db, sid))["stripped_seen_at"] is None
async def test_write_mark_refuses_when_another_run_stored_a_newer_verdict(db, folder):
    # A manual run can overlap the morning job: if it stored NOT_DONE after this
    # run judged MARK, the write must not happen.
    sid = SID + "74"
    path = write(folder, sid, entries())
    facts = sweep.read_facts(path)
    judged = {"size_at_judge": facts.size, "last_entry_ts_at_judge": facts.last_entry_ts}
    await resume_marks.upsert_verdict(
        db, session_id=sid, verdict="NOT_DONE", prompt_hash=sweep.prompt_hash(),
        context_hash=sweep.context_hash(await sweep.session_context(db, sid)), **judged,
    )  # fmt: skip
    before = path.read_bytes()
    assert await sweep.write_mark(db, path, sid, judged, now=NOW) == "not_mark"
    assert path.read_bytes() == before
