"""Detached repo-pulse worker: end-to-end runs against a tmp DB with
migrations applied and fake gh/headless layers (ledger_worker test lineage).

The invariants under test: the FUZZY tier never writes session_ledger in
any mode (proposal-only by construction); the exact tier absorbs ONLY on
the explicit Ledger: marker and ONLY in live mode; the cursor advances
monotonically and only on recorded ok runs; debounced boundaries leave no
run row; reconciliation resolves proposals with the attribution guard;
re-covered windows never re-absorb a reopened item.
"""

from __future__ import annotations

import fcntl
import importlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite
import pytest

from genesis.db.crud import repo_pulse as pulse_crud
from genesis.db.schema._tables import TABLES
from genesis.session_awareness import repo_pulse_worker as rpw
from genesis.session_awareness.repo_pulse_config import DEFAULTS

M58 = importlib.import_module("genesis.db.migrations.0058_session_charters")
M62 = importlib.import_module("genesis.db.migrations.0062_repo_pulse")
M84 = importlib.import_module("genesis.db.migrations.0084_repo_pulse_target_kind")
# The verification lane rides every run: without its table the lane reports
# INCOMPLETE and the run fails by design (it must not let the shared cursor
# retire PRs it could not record). These tests exercise the absorb lanes on a
# normally-migrated install, so the fixture applies it like any other migration.
MVERIF = importlib.import_module("genesis.db.migrations.20260906234824_pr_verifications")

SID = "aaaabbbb-cccc-dddd-eeee-ffff00001111"
ITEM = "0123456789abcdef0123456789abcdef"
MERGED_NEW = "2026-07-16T10:00:00Z"
MERGED_OLD = "2026-07-14T10:00:00Z"


# ── fixtures ─────────────────────────────────────────────────────────────


@pytest.fixture
def pulse_root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "repo_pulse"
    monkeypatch.setattr(rpw, "_pulse_root", lambda: root)
    monkeypatch.setattr(rpw, "load_config", lambda: dict(DEFAULTS))
    # The open-PR lane writes a HOME-anchored cache; redirect it into tmp so the
    # lane (which now runs on every non-debounced worker run) never touches $HOME.
    monkeypatch.setattr(rpw, "open_prs_cache_path", lambda: root / "open_prs.json")
    return root


def test_pulse_root_honors_genesis_home(monkeypatch, tmp_path):
    """The worker's state root must anchor on genesis_home() (honors GENESIS_HOME)
    — the SAME resolver the reader hook uses — so a relocated install keeps the
    lock/cursor + open-PR cache together instead of writing to a bare Path.home()
    the hook would never read."""
    relocated = tmp_path / "relocated_home"
    monkeypatch.setenv("GENESIS_HOME", str(relocated))
    assert rpw._pulse_root() == relocated / "repo_pulse"


@pytest.fixture
def live_mode(monkeypatch):
    monkeypatch.setattr(rpw, "effective_mode", lambda: "live")


@pytest.fixture
async def db_path(tmp_path) -> Path:
    path = tmp_path / "genesis.db"
    pulse_crud._tables_verified = False
    async with aiosqlite.connect(str(path)) as db:
        await M58.up(db)
        await M62.up(db)
        await M84.up(db)  # target_kind column + widened index
        await MVERIF.up(db)  # pr_verifications — see the import note above
        await db.execute(TABLES["follow_ups"])  # the follow-up lane reads this
        await db.commit()
    yield path
    pulse_crud._tables_verified = False


def _pr(number=1080, title="feat: pulse work", body="", merged=MERGED_NEW):
    return {"number": number, "title": title, "body": body, "mergedAt": merged}


def _gh(prs, *, limit_hit=False, error=None, repo="owner/repo"):
    """Fake list_merged_prs — returns a canned listing, records calls."""
    calls: list[dict] = []

    async def fake(**kwargs):
        calls.append(kwargs)
        if error is not None:
            return {"error": error}
        return {
            "repo": repo,
            "prs": sorted(prs, key=lambda p: p["mergedAt"]),
            "limit_hit": limit_hit,
        }

    fake.calls = calls
    return fake


def _open_gh(prs, *, limit_hit=False, error=None, repo="owner/repo"):
    """Fake list_open_prs — canned open-PR listing; records calls."""
    calls: list[dict] = []

    async def fake(**kwargs):
        calls.append(kwargs)
        if error is not None:
            return {"error": error}
        return {"repo": repo, "prs": list(prs), "limit_hit": limit_hit}

    fake.calls = calls
    return fake


def _issue_states(issues, *, repo="owner/repo", error=None):
    """Fake list_issue_states — canned state map; records the numbers asked for."""
    calls: list[dict] = []

    async def fake(numbers, **kwargs):
        calls.append({"numbers": list(numbers), **kwargs})
        if error is not None:
            return {"error": error}
        return {"repo": repo, "issues": dict(issues)}

    fake.calls = calls
    return fake


def _headless(matches=None, *, status="ok", reason=None):
    async def fake(prompt, **kwargs):
        if status != "ok":
            out = {"status": status}
            if reason:
                out["reason"] = reason
            return out
        inner = json.dumps({"matches": matches or []})
        return {"status": "ok", "stdout": json.dumps({"result": inner})}

    return fake


async def _seed_item(
    db_path,
    item_id=ITEM,
    *,
    text="ship the repo-pulse annotator",
    status="open",
    session_id=SID,
    source_ref=None,
    evidence=None,
    created="2026-07-10T00:00:00+00:00",
):
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            "INSERT INTO session_ledger "
            "(id, session_id, text, status, source_ref, added_by, evidence, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'foreground', ?, ?)",
            (item_id, session_id, text, status, source_ref, evidence, created),
        )
        await db.commit()


async def _item_row(db_path, item_id=ITEM) -> dict | None:
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM session_ledger WHERE id = ?", (item_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def _runs(db_path) -> list[dict]:
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        return await pulse_crud.list_runs(db)


async def _anns(db_path, **kw) -> list[dict]:
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        return await pulse_crud.list_annotations(db, **kw)


def _cursor(root: Path) -> dict:
    return json.loads((root / rpw.CURSOR_FILENAME).read_text())


def _write_cursor_file(root: Path, **data):
    root.mkdir(parents=True, exist_ok=True)
    # `verification_through` mirrors `last_merged_at` unless a test overrides
    # it: these tests are about the SHARED cursor, and an absent lane watermark
    # deliberately means "re-cover the lookback" (#1836), which would otherwise
    # make every such fixture exercise the verification lane's recovery path by
    # accident instead of the behaviour it names. The recovery path has its own
    # tests in test_repo_pulse_verification_lane.py.
    base = {"last_merged_at": None, "last_run_ts": None, "runs": 0}
    base.update(data)
    base.setdefault("verification_through", base.get("last_merged_at"))
    (root / rpw.CURSOR_FILENAME).write_text(json.dumps(base))


async def _run(
    db_path, monkeypatch, *, gh, headless=None, force=True, open_gh=None, issue_states=None, **kw
):
    monkeypatch.setattr(rpw, "list_merged_prs", gh)
    # The open-PR lane runs on every non-debounced worker run — default it to an
    # empty valid listing so unrelated tests never reach the real gh CLI.
    monkeypatch.setattr(rpw, "list_open_prs", open_gh or _open_gh([]))
    monkeypatch.setattr(rpw, "run_headless_json", headless or _headless([]))
    # The issue-state lane runs on every tick with a posted issue; default it to
    # a valid empty answer for the same reason.
    monkeypatch.setattr(rpw, "list_issue_states", issue_states or _issue_states({}))
    return await rpw.run_pulse_worker(trigger="manual", force=force, db_path=db_path, **kw)


# ── mode matrix ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_off_mode_leaves_zero_trace(pulse_root, db_path, monkeypatch):
    monkeypatch.setattr(rpw, "effective_mode", lambda: "off")
    out = await _run(db_path, monkeypatch, gh=_gh([_pr()]))
    assert out == {"status": "skipped_off"}
    assert await _runs(db_path) == []
    assert not pulse_root.exists()  # no lock, no cursor, no dir


@pytest.mark.asyncio
async def test_env_kill_switch(pulse_root, db_path, monkeypatch, live_mode):
    monkeypatch.setenv("GENESIS_REPO_PULSE_DISABLED", "1")
    out = await _run(db_path, monkeypatch, gh=_gh([_pr()]))
    assert out == {"status": "skipped_disabled"}
    assert await _runs(db_path) == []


@pytest.mark.asyncio
async def test_live_mode_marker_absorbs_with_evidence(pulse_root, db_path, monkeypatch, live_mode):
    await _seed_item(db_path)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr(body=f"Ledger: {ITEM}")]))
    assert out["status"] == "ok"
    assert out["absorbed"] == [ITEM]
    row = await _item_row(db_path)
    assert row["status"] == "absorbed"
    assert "PR #1080" in row["evidence"]
    assert "[repo-pulse exact]" in row["evidence"]
    anns = await _anns(db_path)
    assert len(anns) == 1
    assert anns[0]["tier"] == "exact"
    assert anns[0]["status"] == "applied"
    assert anns[0]["rationale"] == "ledger-marker"
    # cursor advanced to the max processed mergedAt
    assert _cursor(pulse_root)["last_merged_at"] == MERGED_NEW


@pytest.mark.asyncio
async def test_propose_only_mode_never_calls_ledger_update(pulse_root, db_path, monkeypatch):
    monkeypatch.setattr(rpw, "effective_mode", lambda: "propose_only")

    async def boom(*a, **kw):  # pragma: no cover — the assertion IS non-invocation
        raise AssertionError("ledger_update must not be called in propose_only")

    monkeypatch.setattr(rpw, "ledger_update", boom)
    await _seed_item(db_path)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr(body=f"Ledger: {ITEM}")]))
    assert out["status"] == "ok"
    assert (await _item_row(db_path))["status"] == "open"
    anns = await _anns(db_path)
    assert anns[0]["status"] == "proposed"
    assert anns[0]["rationale"] == "ledger-marker (propose_only)"


@pytest.mark.asyncio
async def test_bare_hex_is_proposed_even_in_live(pulse_root, db_path, monkeypatch, live_mode):
    await _seed_item(db_path)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr(body=f"relates to {ITEM}")]))
    assert out["status"] == "ok"
    assert (await _item_row(db_path))["status"] == "open"
    anns = await _anns(db_path)
    assert anns[0]["tier"] == "exact"
    assert anns[0]["status"] == "proposed"
    assert anns[0]["rationale"] == "bare-hex"


# ── THE invariant: fuzzy never writes the live ledger ────────────────────


@pytest.mark.asyncio
async def test_fuzzy_matches_never_write_session_ledger(
    pulse_root, db_path, monkeypatch, live_mode
):
    await _seed_item(db_path)
    before = await _item_row(db_path)
    out = await _run(
        db_path,
        monkeypatch,
        gh=_gh([_pr()]),  # no hex anywhere — fuzzy only
        headless=_headless([{"item": 1, "pr": 1, "confidence": 0.95, "reason": "same work"}]),
    )
    assert out["status"] == "ok"
    assert out["n_fuzzy"] == 1
    anns = await _anns(db_path)
    assert anns[0]["tier"] == "fuzzy"
    assert anns[0]["status"] == "proposed"
    assert anns[0]["confidence"] == 0.95
    after = await _item_row(db_path)
    assert after == before  # byte-identical row: status open, updated_at untouched


@pytest.mark.asyncio
async def test_no_pulse_inserts_into_session_ledger(pulse_root, db_path, monkeypatch, live_mode):
    """Pulse only UPDATEs — it must never add rows (added_by='pulse' is
    reserved for a future writer, not this one)."""
    await _seed_item(db_path)
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([_pr(body=f"Ledger: {ITEM}")]),
        headless=_headless([{"item": 1, "pr": 1, "confidence": 0.9, "reason": "x"}]),
    )
    async with aiosqlite.connect(str(db_path)) as db:
        cur = await db.execute("SELECT COUNT(*) FROM session_ledger")
        assert (await cur.fetchone())[0] == 1


# ── cursor + debounce ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cursor_not_advanced_on_gh_failure(pulse_root, db_path, monkeypatch, live_mode):
    _write_cursor_file(pulse_root, last_merged_at=MERGED_OLD)
    out = await _run(db_path, monkeypatch, gh=_gh([], error="pr list failed (rc=1)"))
    assert out["status"] == "failed"
    runs = await _runs(db_path)
    assert runs[0]["status"] == "failed"
    assert "pr list failed" in runs[0]["detail"]
    cur = _cursor(pulse_root)
    assert cur["last_merged_at"] == MERGED_OLD  # untouched
    assert cur["last_run_ts"] is not None  # but the attempt still debounces


@pytest.mark.asyncio
async def test_cursor_not_advanced_on_fuzzy_timeout(pulse_root, db_path, monkeypatch, live_mode):
    await _seed_item(db_path)
    _write_cursor_file(pulse_root, last_merged_at=MERGED_OLD)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr()]), headless=_headless(status="timeout"))
    assert out["status"] == "timeout"
    assert (await _runs(db_path))[0]["status"] == "timeout"
    assert _cursor(pulse_root)["last_merged_at"] == MERGED_OLD


@pytest.mark.asyncio
async def test_fuzzy_failure_still_persists_exact_work(pulse_root, db_path, monkeypatch, live_mode):
    """Exact absorbs land even when the fuzzy call dies — and the run row
    carries the exact annotations so nothing is invisible."""
    await _seed_item(db_path)
    second = "fedcba9876543210fedcba9876543210"
    await _seed_item(db_path, second, text="another open item")
    out = await _run(
        db_path,
        monkeypatch,
        gh=_gh([_pr(body=f"Ledger: {ITEM}")]),
        headless=_headless(status="failed", reason="exit_1"),
    )
    assert out["status"] == "failed"
    assert out["n_exact"] == 1
    assert (await _item_row(db_path))["status"] == "absorbed"
    anns = await _anns(db_path)
    assert [a["status"] for a in anns] == ["applied"]
    assert _cursor(pulse_root)["last_merged_at"] is None  # window re-covers


@pytest.mark.asyncio
async def test_cursor_advance_is_monotonic(pulse_root, db_path, monkeypatch, live_mode):
    _write_cursor_file(pulse_root, last_merged_at="2026-07-17T00:00:00Z")
    # a stale worker processing an older window must not regress the cursor
    out = await _run(db_path, monkeypatch, gh=_gh([_pr(merged="2026-07-18T00:00:00Z")]))
    assert out["status"] == "ok"
    assert _cursor(pulse_root)["last_merged_at"] == "2026-07-18T00:00:00Z"


@pytest.mark.asyncio
async def test_debounce_exits_silently_without_run_row(pulse_root, db_path, monkeypatch, live_mode):
    _write_cursor_file(pulse_root, last_run_ts=datetime.now(UTC).isoformat())
    out = await _run(db_path, monkeypatch, gh=_gh([_pr()]), force=False)
    assert out == {"status": "debounced"}
    assert await _runs(db_path) == []


@pytest.mark.asyncio
async def test_stale_last_run_does_not_debounce(pulse_root, db_path, monkeypatch, live_mode):
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    _write_cursor_file(pulse_root, last_run_ts=old)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr()]), force=False)
    assert out["status"] == "ok"


@pytest.mark.asyncio
async def test_no_new_prs_records_and_keeps_cursor(pulse_root, db_path, monkeypatch, live_mode):
    _write_cursor_file(pulse_root, last_merged_at=MERGED_NEW)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr(merged=MERGED_OLD)]))
    assert out["status"] == "no_new_prs"
    runs = await _runs(db_path)
    assert runs[0]["status"] == "no_new_prs"
    assert _cursor(pulse_root)["last_merged_at"] == MERGED_NEW


@pytest.mark.asyncio
async def test_limit_hit_paginates_to_full_coverage(pulse_root, db_path, monkeypatch, live_mode):
    """A capped window must page DOWN (merged:since..until) until complete —
    advancing the cursor past silently-dropped older PRs strands them forever
    (Codex P1 on #1081)."""
    newest = [_pr(number=1090 + i, merged=f"2026-07-16T10:00:{i:02d}Z") for i in range(3)]
    older = [_pr(number=1080 + i, merged=f"2026-07-15T10:00:{i:02d}Z") for i in range(2)]
    calls: list[dict] = []

    async def paged_gh(**kwargs):
        calls.append(kwargs)
        if kwargs.get("until_date") is None:
            return {
                "repo": "o/r",
                "prs": sorted(newest, key=lambda p: p["mergedAt"]),
                "limit_hit": True,
            }
        return {
            "repo": "o/r",
            "prs": sorted(older, key=lambda p: p["mergedAt"]),
            "limit_hit": False,
        }

    out = await _run(db_path, monkeypatch, gh=paged_gh)
    assert out["status"] == "ok"
    assert out["n_prs"] == 5  # full coverage: both pages
    assert calls[1]["until_date"] == "2026-07-16"  # oldest returned date, page 2 bound
    run = (await _runs(db_path))[0]
    assert "limit_hit" in run["detail"]
    assert _cursor(pulse_root)["last_merged_at"] == "2026-07-16T10:00:02Z"


@pytest.mark.asyncio
async def test_unresolvable_limit_hit_fails_without_cursor_advance(
    pulse_root, db_path, monkeypatch, live_mode
):
    """If paging can't shrink the window (>limit PRs merged on one day), the
    run records failed and the cursor stays put — loud and retryable, never
    a silent hole behind an advanced cursor."""
    _write_cursor_file(pulse_root, last_merged_at=MERGED_OLD)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr()], limit_hit=True))
    assert out["status"] == "failed"
    run = (await _runs(db_path))[0]
    assert run["status"] == "failed"
    assert "limit_hit_unresolved" in run["detail"]
    assert _cursor(pulse_root)["last_merged_at"] == MERGED_OLD


@pytest.mark.asyncio
async def test_lock_busy_recorded(pulse_root, db_path, monkeypatch, live_mode):
    pulse_root.mkdir(parents=True)
    holder = (pulse_root / rpw.LOCK_FILENAME).open("w")
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = await _run(db_path, monkeypatch, gh=_gh([_pr()]))
        assert out == {"status": "lock_busy"}
        assert (await _runs(db_path))[0]["status"] == "lock_busy"
    finally:
        holder.close()


@pytest.mark.asyncio
async def test_pre_migration_write_miss_preserves_cursor(
    pulse_root, tmp_path, monkeypatch, live_mode
):
    """Un-migrated DB: run completes, nothing recorded, cursor untouched —
    the window replays once the migration lands."""
    bare = tmp_path / "bare.db"
    async with aiosqlite.connect(str(bare)) as db:
        await M58.up(db)  # ledger exists, pulse tables don't
        await db.commit()
    pulse_crud._tables_verified = False
    out = await _run(bare, monkeypatch, gh=_gh([_pr()]))
    assert out["status"] == "failed"
    assert not (pulse_root / rpw.CURSOR_FILENAME).exists()


@pytest.mark.asyncio
async def test_pre_migration_never_absorbs_ledger(pulse_root, tmp_path, monkeypatch, live_mode):
    """A marker PR against an un-migrated DB must NOT absorb the ledger row:
    the annotation record could not land, so the action would be invisible
    and unguarded on replay (Codex P1 on #1081). Verify storage BEFORE
    mutating the live ledger."""
    bare = tmp_path / "bare.db"
    async with aiosqlite.connect(str(bare)) as db:
        await M58.up(db)  # ledger exists, pulse tables don't
        await db.commit()
    pulse_crud._tables_verified = False
    await _seed_item(bare)
    out = await _run(bare, monkeypatch, gh=_gh([_pr(body=f"Ledger: {ITEM}")]))
    assert out["status"] == "failed"
    assert out.get("absorbed", []) == []
    assert (await _item_row(bare))["status"] == "open"  # untouched
    # once the migration lands, the replayed window absorbs normally.
    # (follow_ups table intentionally still absent — exercises the follow-up
    # lane's graceful pre-migration skip, so the ledger absorb still succeeds.)
    async with aiosqlite.connect(str(bare)) as db:
        await M62.up(db)
        await M84.up(db)  # target_kind — record_run writes it
        await MVERIF.up(db)  # else the verification lane reports incomplete → failed run
        await db.commit()
    pulse_crud._tables_verified = False
    out2 = await _run(bare, monkeypatch, gh=_gh([_pr(body=f"Ledger: {ITEM}")]))
    assert out2["status"] == "ok"
    assert (await _item_row(bare))["status"] == "absorbed"


@pytest.mark.asyncio
async def test_ledger_read_failure_fails_run_and_keeps_cursor(
    pulse_root, db_path, monkeypatch, live_mode
):
    """A transient ledger-read failure must FAIL the run, not masquerade as
    'no open items' — recording ok would advance the cursor past PRs whose
    matches were never computed (Codex P2 round 2 on #1081)."""
    _write_cursor_file(pulse_root, last_merged_at=MERGED_OLD)

    async def boom(*a, **kw):
        raise sqlite_err()

    def sqlite_err():
        import sqlite3

        return sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(rpw, "ledger_all", boom)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr()]))
    assert out["status"] == "failed"
    run = (await _runs(db_path))[0]
    assert run["status"] == "failed"
    assert "ledger_read_failed" in run["detail"]
    assert _cursor(pulse_root)["last_merged_at"] == MERGED_OLD


@pytest.mark.asyncio
async def test_second_marker_pr_same_item_does_not_overwrite_evidence(
    pulse_root, db_path, monkeypatch, live_mode
):
    """Two PRs in ONE window citing the same item: the first (oldest) absorbs;
    the second becomes a proposal — never a second absorb that overwrites the
    first PR's evidence (Codex P2 round 2 on #1081)."""
    await _seed_item(db_path)
    prs = [
        _pr(number=1080, merged="2026-07-16T09:00:00Z", body=f"Ledger: {ITEM}"),
        _pr(number=1081, merged="2026-07-16T10:00:00Z", body=f"Ledger: {ITEM}"),
    ]
    out = await _run(db_path, monkeypatch, gh=_gh(prs))
    assert out["status"] == "ok"
    assert out["absorbed"] == [ITEM]
    row = await _item_row(db_path)
    assert "PR #1080" in row["evidence"]  # the first absorber's attribution survives
    assert "PR #1081" not in row["evidence"]
    by_pr = {a["pr_number"]: a for a in await _anns(db_path)}
    assert by_pr[1080]["status"] == "applied"
    assert by_pr[1081]["status"] == "proposed"
    assert "absorbed earlier this run" in by_pr[1081]["rationale"]


# ── re-absorb guard ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reopened_item_not_reabsorbed_on_recovered_window(
    pulse_root, db_path, monkeypatch, live_mode
):
    await _seed_item(db_path)
    gh = _gh([_pr(body=f"Ledger: {ITEM}")])
    out = await _run(db_path, monkeypatch, gh=gh)
    assert out["absorbed"] == [ITEM]
    # the user reopens the item; a later run re-covers the same window
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute("UPDATE session_ledger SET status = 'open' WHERE id = ?", (ITEM,))
        await db.commit()
    (pulse_root / rpw.CURSOR_FILENAME).unlink()  # force full re-coverage
    out2 = await _run(db_path, monkeypatch, gh=gh)
    assert out2["status"] == "ok"
    assert out2["absorbed"] == []
    assert (await _item_row(db_path))["status"] == "open"
    applied = [a for a in await _anns(db_path) if a["status"] == "applied"]
    assert len(applied) == 1  # the original annotation, no duplicate


# ── reconciliation ───────────────────────────────────────────────────────


async def _seed_proposal(db_path, ann_id, item_id, pr_number, observed_at=None):
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        await pulse_crud.record_run(
            db,
            run_id=f"seed-{ann_id}",
            started_at="2026-07-15T00:00:00+00:00",
            finished_at="2026-07-15T00:00:01+00:00",
            trigger="manual",
            repo="o/r",
            cursor_before=None,
            cursor_after=None,
            status="ok",
            annotations=[
                {
                    "id": ann_id,
                    "observed_at": observed_at or datetime.now(UTC).isoformat(),
                    "tier": "fuzzy",
                    "item_id": item_id,
                    "item_session_id": SID,
                    "item_text": "t",
                    "pr_number": pr_number,
                    "status": "proposed",
                    "confidence": 0.9,
                }
            ],
        )


@pytest.mark.asyncio
async def test_reconcile_transitions(pulse_root, db_path, monkeypatch, live_mode):
    i_confirmed = "1111111111111111aaaaaaaaaaaaaaaa"
    i_other = "2222222222222222aaaaaaaaaaaaaaaa"
    i_dropped = "3333333333333333aaaaaaaaaaaaaaaa"
    i_done = "4444444444444444aaaaaaaaaaaaaaaa"
    i_fresh = "5555555555555555aaaaaaaaaaaaaaaa"
    i_stale = "6666666666666666aaaaaaaaaaaaaaaa"
    await _seed_item(db_path, i_confirmed, status="absorbed", evidence="PR #1080: pulse (merged x)")
    await _seed_item(db_path, i_other, status="absorbed", evidence="PR #999: other work")
    await _seed_item(db_path, i_dropped, status="dropped")
    await _seed_item(db_path, i_done, status="done")
    await _seed_item(db_path, i_fresh, status="open")
    await _seed_item(db_path, i_stale, status="open")
    for n, (ann, item) in enumerate(
        [
            ("a-conf", i_confirmed),
            ("a-other", i_other),
            ("a-drop", i_dropped),
            ("a-done", i_done),
            ("a-fresh", i_fresh),
        ]
    ):
        await _seed_proposal(db_path, ann, item, 1080 + (0 if ann == "a-conf" else n))
    await _seed_proposal(db_path, "a-stale", i_stale, 1099, observed_at="2026-05-01T00:00:00+00:00")
    await _seed_proposal(db_path, "a-orphan", "9999999999999999aaaaaaaaaaaaaaaa", 1098)
    pulse_crud._tables_verified = False

    out = await _run(db_path, monkeypatch, gh=_gh([]))  # no new prs; reconcile still runs
    assert out["status"] == "no_new_prs"
    by_id = {a["id"]: a for a in await _anns(db_path)}
    assert by_id["a-conf"]["status"] == "confirmed"
    assert by_id["a-other"]["status"] == "superseded"  # attribution guard
    assert by_id["a-other"]["resolution_ref"] == "absorbed_via_other_evidence"
    assert by_id["a-drop"]["status"] == "rejected"
    assert by_id["a-done"]["status"] == "superseded"
    assert by_id["a-fresh"]["status"] == "proposed"  # live proposal untouched
    assert by_id["a-stale"]["status"] == "superseded"
    assert by_id["a-stale"]["resolution_ref"] == "stale_30d"
    assert by_id["a-orphan"]["status"] == "superseded"
    assert by_id["a-orphan"]["resolution_ref"] == "item_missing"
    assert "reconciled" in (await _runs(db_path))[0]["detail"]


# ── fuzzy shaping ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fuzzy_skips_pairs_already_exact_matched(pulse_root, db_path, monkeypatch, live_mode):
    """propose_only: the exact tier already carries the (item, pr) pair —
    a fuzzy echo of the same pair is noise, not a second signal."""
    monkeypatch.setattr(rpw, "effective_mode", lambda: "propose_only")
    await _seed_item(db_path)
    out = await _run(
        db_path,
        monkeypatch,
        gh=_gh([_pr(body=f"Ledger: {ITEM}")]),
        headless=_headless([{"item": 1, "pr": 1, "confidence": 0.9, "reason": "dup"}]),
    )
    assert out["status"] == "ok"
    assert out["n_exact"] == 1
    assert out["n_fuzzy"] == 0
    assert [a["tier"] for a in await _anns(db_path)] == ["exact"]


@pytest.mark.asyncio
async def test_fuzzy_proposal_cap(pulse_root, db_path, monkeypatch, live_mode):
    monkeypatch.setattr(rpw, "load_config", lambda: dict(DEFAULTS, max_proposals_per_run=2))
    await _seed_item(db_path)
    prs = [_pr(number=1080 + i, merged=f"2026-07-16T10:00:{i:02d}Z") for i in range(5)]
    matches = [
        {"item": 1, "pr": i + 1, "confidence": 0.5 + i / 10, "reason": "r"} for i in range(5)
    ]
    out = await _run(db_path, monkeypatch, gh=_gh(prs), headless=_headless(matches))
    assert out["n_fuzzy"] == 2
    confs = sorted(a["confidence"] for a in await _anns(db_path))
    assert confs == [0.8, 0.9]  # highest-confidence first


@pytest.mark.asyncio
async def test_no_open_items_skips_fuzzy_but_records(pulse_root, db_path, monkeypatch, live_mode):
    called = []

    async def fake_headless(*a, **kw):  # pragma: no cover
        called.append(1)
        return {"status": "ok", "stdout": "{}"}

    monkeypatch.setattr(rpw, "run_headless_json", fake_headless)
    monkeypatch.setattr(rpw, "list_merged_prs", _gh([_pr()]))
    out = await rpw.run_pulse_worker(trigger="manual", force=True, db_path=db_path)
    assert out["status"] == "ok"
    assert out["n_open_items"] == 0
    assert called == []  # no Haiku call burned on an empty ledger
    runs = await _runs(db_path)
    assert runs[0]["model"] is None  # fuzzy never ran
    assert _cursor(rpw._pulse_root())["last_merged_at"] == MERGED_NEW


# ── follow-up lane (a8a4f59e): standalone follow_up reconciliation ────────

FU = "aaaa1111bbbb2222cccc3333dddd4444"
MERGED_NEXT = "2026-07-17T10:00:00Z"


async def _seed_followup(
    db_path,
    fu_id=FU,
    *,
    content="ship OfficeCLI deliverables",
    status="pending",
    pinned=0,
    kind="follow_up",
    resolution_notes=None,
    created="2026-07-10T00:00:00+00:00",
):
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            "INSERT INTO follow_ups "
            "(id, source, content, reason, strategy, status, priority, pinned, "
            "kind, resolution_notes, created_at) "
            "VALUES (?, 'test', ?, 'r', 'ego_judgment', ?, 'medium', ?, ?, ?, ?)",
            (fu_id, content, status, pinned, kind, resolution_notes, created),
        )
        await db.commit()


async def _followup_row(db_path, fu_id=FU) -> dict | None:
    async with aiosqlite.connect(str(db_path)) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM follow_ups WHERE id = ?", (fu_id,))
        row = await cur.fetchone()
        return dict(row) if row else None


@pytest.mark.asyncio
async def test_followup_marker_absorbs_in_live(pulse_root, db_path, monkeypatch, live_mode):
    await _seed_followup(db_path)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr(body=f"Follow-up: {FU}")]))
    assert out["status"] == "ok"
    row = await _followup_row(db_path)
    assert row["status"] == "completed"
    assert "PR #1080" in row["resolution_notes"]
    assert "[repo-pulse follow-up]" in row["resolution_notes"]
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1
    assert anns[0]["status"] == "applied"
    assert anns[0]["target_kind"] == "follow_up"
    assert anns[0]["item_text"] == "ship OfficeCLI deliverables"  # content, not text
    assert anns[0]["rationale"] == "follow-up-marker"


@pytest.mark.asyncio
async def test_followup_pinned_marker_is_proposal(pulse_root, db_path, monkeypatch, live_mode):
    await _seed_followup(db_path, pinned=1)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr(body=f"Follow-up: {FU}")]))
    assert out["status"] == "ok"
    assert (await _followup_row(db_path))["status"] == "pending"  # never auto-resolved
    anns = await _anns(db_path, target_kind="follow_up")
    assert anns[0]["status"] == "proposed"
    assert "pinned" in anns[0]["rationale"]


@pytest.mark.asyncio
async def test_followup_bare_hex_is_proposal_in_live(pulse_root, db_path, monkeypatch, live_mode):
    await _seed_followup(db_path)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr(body=f"see {FU} from triage")]))
    assert out["status"] == "ok"
    assert (await _followup_row(db_path))["status"] == "pending"
    anns = await _anns(db_path, target_kind="follow_up")
    assert anns[0]["status"] == "proposed"
    assert anns[0]["rationale"] == "bare-hex"


@pytest.mark.asyncio
async def test_followup_tabled_lane_excluded(pulse_root, db_path, monkeypatch, live_mode):
    await _seed_followup(db_path, kind="tabled")
    out = await _run(db_path, monkeypatch, gh=_gh([_pr(body=f"Follow-up: {FU}")]))
    assert out["status"] == "ok"
    assert (await _followup_row(db_path))["status"] == "pending"  # tabled never touched
    assert await _anns(db_path, target_kind="follow_up") == []


@pytest.mark.asyncio
async def test_followup_marker_proposed_in_propose_only(pulse_root, db_path, monkeypatch):
    monkeypatch.setattr(rpw, "effective_mode", lambda: "propose_only")
    await _seed_followup(db_path)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr(body=f"Follow-up: {FU}")]))
    assert out["status"] == "ok"
    assert (await _followup_row(db_path))["status"] == "pending"
    anns = await _anns(db_path, target_kind="follow_up")
    assert anns[0]["status"] == "proposed"
    assert "propose_only" in anns[0]["rationale"]


@pytest.mark.asyncio
async def test_followup_proposal_survives_reconcile_while_open(
    pulse_root, db_path, monkeypatch, live_mode
):
    """The architect BLOCKER: a follow_up-target proposal must NOT be superseded
    by the reconcile sweep while its follow_up is still open. A ledger-only
    reconcile would look the id up in the ledger dict, miss it, and kill the
    proposal ('item_missing') every run."""
    await _seed_followup(db_path)
    await _run(db_path, monkeypatch, gh=_gh([_pr(number=1080, body=f"see {FU}")]))
    assert (await _anns(db_path, target_kind="follow_up"))[0]["status"] == "proposed"
    # a later run reconciles at its start; the follow_up is still pending
    await _run(
        db_path, monkeypatch, gh=_gh([_pr(number=1081, body="unrelated", merged=MERGED_NEXT)])
    )
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1
    assert anns[0]["status"] == "proposed"  # SURVIVES — the BLOCKER fix


# ── issue-close lane (WS-A): contributor-PR close reconciliation ───────────
# A contributor PR that CLOSES a Genesis-posted issue (Closes #N) resolves the
# follow_up that spawned the issue — riding the same absorb+annotate machinery.

CLOSE_REPO = "owner/repo"  # matches _gh's default fake repo slug


async def _seed_posted_issue(
    db_path, *, issue_number=101, source_ref=FU, repo=CLOSE_REPO, status="posted"
):
    """Create pending_issue_posts (absent from the base fixture) + one row."""
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(TABLES["pending_issue_posts"])
        await db.execute(
            "INSERT INTO pending_issue_posts "
            "(id, request_id, repo, title, body, source, source_ref, cell_domain, "
            " cell_verb, cell_risk_class, held_at, mode, status, issue_number) "
            "VALUES (?, ?, ?, 't', 'b', 'follow_up', ?, 'github', 'issue_create', "
            " 'bulk', '2026-07-10T00:00:00', 'live', ?, ?)",
            (
                f"pp-{issue_number}",
                f"req-{issue_number}",
                repo,
                source_ref,
                status,
                issue_number if status == "posted" else None,
            ),
        )
        await db.commit()


def _close_ref(number, repo=CLOSE_REPO):
    owner, _, name = repo.partition("/")
    return {
        "number": number,
        "repository": {"name": name, "owner": {"login": owner}},
        "url": f"https://github.com/{repo}/issues/{number}",
    }


def _pr_closes(number=1300, base="main", refs=None, merged=MERGED_NEW):
    pr = _pr(number=number, title="fix: contributor patch", merged=merged)
    pr["baseRefName"] = base
    pr["closingIssuesReferences"] = refs if refs is not None else [_close_ref(101)]
    return pr


@pytest.fixture
def default_branch_main(monkeypatch):
    async def fake(*a, **k):
        return "main"

    monkeypatch.setattr(rpw, "resolve_default_branch", fake)


@pytest.mark.asyncio
async def test_issue_close_absorbs_in_live(
    pulse_root, db_path, monkeypatch, live_mode, default_branch_main
):
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr_closes(refs=[_close_ref(101)])]))
    assert out["status"] == "ok"
    row = await _followup_row(db_path)
    assert row["status"] == "completed"
    assert "PR #1300" in row["resolution_notes"]
    assert "[repo-pulse issue-close]" in row["resolution_notes"]
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1
    assert anns[0]["status"] == "applied"
    assert anns[0]["rationale"] == "issue-close (Closes #N)"


@pytest.mark.asyncio
async def test_issue_close_pinned_is_proposal(
    pulse_root, db_path, monkeypatch, live_mode, default_branch_main
):
    await _seed_followup(db_path, pinned=1)
    await _seed_posted_issue(db_path)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr_closes()]))
    assert out["status"] == "ok"
    assert (await _followup_row(db_path))["status"] == "pending"  # never auto-resolved
    anns = await _anns(db_path, target_kind="follow_up")
    assert anns[0]["status"] == "proposed"
    assert "pinned" in anns[0]["rationale"]


@pytest.mark.asyncio
async def test_issue_close_propose_only(pulse_root, db_path, monkeypatch, default_branch_main):
    monkeypatch.setattr(rpw, "effective_mode", lambda: "propose_only")
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr_closes()]))
    assert out["status"] == "ok"
    assert (await _followup_row(db_path))["status"] == "pending"
    anns = await _anns(db_path, target_kind="follow_up")
    assert anns[0]["status"] == "proposed"
    assert "propose_only" in anns[0]["rationale"]


@pytest.mark.asyncio
async def test_issue_close_non_default_branch_no_absorb(
    pulse_root, db_path, monkeypatch, live_mode, default_branch_main
):
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr_closes(base="release/2.0")]))
    assert out["status"] == "ok"
    assert (await _followup_row(db_path))["status"] == "pending"  # branch guard held
    assert await _anns(db_path, target_kind="follow_up") == []


@pytest.mark.asyncio
async def test_issue_close_missing_table_skips_not_fails(
    pulse_root, db_path, monkeypatch, live_mode
):
    # pending_issue_posts absent (pre-#1341 install) -> lane skips, run still ok.
    await _seed_followup(db_path)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr_closes()]))
    assert out["status"] == "ok"
    assert (await _followup_row(db_path))["status"] == "pending"
    assert await _anns(db_path, target_kind="follow_up") == []


@pytest.mark.asyncio
async def test_issue_close_dedup_guard_across_runs(
    pulse_root, db_path, monkeypatch, default_branch_main
):
    # propose_only keeps the follow_up OPEN, so a re-covered window re-matches it —
    # the annotation_exists guard must prevent a duplicate annotation.
    monkeypatch.setattr(rpw, "effective_mode", lambda: "propose_only")
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path)
    await _run(db_path, monkeypatch, gh=_gh([_pr_closes(number=1300)]))
    await _run(db_path, monkeypatch, gh=_gh([_pr_closes(number=1300, merged=MERGED_NEXT)]))
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1  # same (tier, target_kind, item_id, pr_number) key -> guarded


@pytest.mark.asyncio
async def test_issue_close_posted_index_read_failure_fails_run(
    pulse_root, db_path, monkeypatch, live_mode, default_branch_main
):
    # A GENUINE posted-index read failure (None, not {}) must FAIL the run and
    # keep the cursor — never a false absorb, never a silent skip.
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path)

    async def _boom(*a, **k):
        return None

    monkeypatch.setattr(rpw, "_load_posted_index", _boom)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr_closes()]))
    assert out["status"] == "failed"
    assert out["detail"] == "posted_index_read_failed"
    assert (await _followup_row(db_path))["status"] == "pending"  # no absorb
    assert await _anns(db_path, target_kind="follow_up") == []
    assert not _cursor(pulse_root).get("last_merged_at")  # cursor not advanced


@pytest.mark.asyncio
async def test_issue_close_default_branch_unresolved_fails_run(
    pulse_root, db_path, monkeypatch, live_mode
):
    # The default branch can't be confirmed (resolve_default_branch -> None). The
    # lane must NOT fall through to an end-of-run ok that advances the cursor PAST
    # the skipped closing PR (permanently dropping the close event) — it FAILS the
    # run and keeps the cursor so the window re-covers next run.
    _write_cursor_file(pulse_root, last_merged_at=MERGED_OLD)
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)

    async def _unresolved(*a, **k):
        return None

    monkeypatch.setattr(rpw, "resolve_default_branch", _unresolved)
    out = await _run(db_path, monkeypatch, gh=_gh([_pr_closes(refs=[_close_ref(101)])]))
    assert out["status"] == "failed"
    assert out["detail"] == "default_branch_unresolved"
    assert (await _followup_row(db_path))["status"] == "pending"  # no absorb
    assert await _anns(db_path, target_kind="follow_up") == []
    # cursor NOT advanced past the skipped closing PR (stays at the seeded value)
    assert _cursor(pulse_root)["last_merged_at"] == MERGED_OLD


# ── issue-state lane (issue #1779): observe issue closure directly ─────────
# A hand-closed / not-planned / direct-push issue produces no merged PR, so the
# PR lanes above can never see it. This lane reads the issues' own state for the
# bounded set Genesis filed.


def _issue_state(
    number=101,
    *,
    state="CLOSED",
    reason="COMPLETED",
    title="the public issue",
    closed="2026-07-11T00:00:00Z",
):
    return {
        "state": state,
        "stateReason": reason,
        "closedAt": closed,
        "title": title,
        "_number": number,
    }


def _state_map(*rows):
    return {r["_number"]: {k: v for k, v in r.items() if k != "_number"} for r in rows}


@pytest.mark.asyncio
async def test_issue_state_hand_closed_completed_absorbs_in_live(
    pulse_root, db_path, monkeypatch, live_mode
):
    # No merged PR at all: the empty PR window is exactly the case the old lanes
    # could never observe, and the run must not return no_new_prs.
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    states = _issue_states(_state_map(_issue_state()))
    out = await _run(db_path, monkeypatch, gh=_gh([]), issue_states=states)
    assert out["status"] == "ok"
    row = await _followup_row(db_path)
    assert row["status"] == "completed"
    assert "issue #101" in row["resolution_notes"]
    assert "[repo-pulse issue-state]" in row["resolution_notes"]
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1
    assert anns[0]["status"] == "applied"
    assert anns[0]["rationale"] == "issue-state (closed as completed)"
    assert states.calls[0]["numbers"] == [101]


@pytest.mark.asyncio
async def test_issue_state_not_planned_is_proposal_only(
    pulse_root, db_path, monkeypatch, live_mode
):
    # An abandoned issue is not evidence the work is done and follow_ups has no
    # 'dropped' status: never auto-write, surface the proposal for a human.
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    out = await _run(
        db_path,
        monkeypatch,
        gh=_gh([]),
        issue_states=_issue_states(_state_map(_issue_state(reason="NOT_PLANNED"))),
    )
    assert out["status"] == "ok"
    assert (await _followup_row(db_path))["status"] == "pending"
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1
    assert anns[0]["status"] == "proposed"
    assert anns[0]["rationale"] == "issue-state (closed as not planned)"


@pytest.mark.asyncio
async def test_issue_state_unknown_reason_is_proposal(
    pulse_root, db_path, monkeypatch, live_mode
):
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([]),
        issue_states=_issue_states(_state_map(_issue_state(reason=None))),
    )
    assert (await _followup_row(db_path))["status"] == "pending"
    anns = await _anns(db_path, target_kind="follow_up")
    assert anns[0]["rationale"] == "issue-state (closed as reason unknown)"


@pytest.mark.asyncio
async def test_issue_state_pinned_is_proposal(pulse_root, db_path, monkeypatch, live_mode):
    await _seed_followup(db_path, pinned=1)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    await _run(db_path, monkeypatch, gh=_gh([]), issue_states=_issue_states(_state_map(_issue_state())))
    assert (await _followup_row(db_path))["status"] == "pending"  # never auto-resolved
    anns = await _anns(db_path, target_kind="follow_up")
    assert anns[0]["status"] == "proposed"
    assert "pinned" in anns[0]["rationale"]


@pytest.mark.asyncio
async def test_issue_state_propose_only_is_deduped_across_runs(
    pulse_root, db_path, monkeypatch
):
    monkeypatch.setattr(rpw, "effective_mode", lambda: "propose_only")
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    states = _issue_states(_state_map(_issue_state()))
    await _run(db_path, monkeypatch, gh=_gh([]), issue_states=states)
    await _run(db_path, monkeypatch, gh=_gh([]), issue_states=states)
    assert (await _followup_row(db_path))["status"] == "pending"
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1  # per-issue re-absorb guard, not a duplicate per run
    assert "propose_only" in anns[0]["rationale"]


@pytest.mark.asyncio
async def test_issue_state_pr_linked_issue_leaves_attribution_to_pr_lane(
    pulse_root, db_path, monkeypatch, live_mode, default_branch_main
):
    # A merged PR in the window closes the issue: the PR lane owns the match and
    # the state lane must not preempt it with weaker evidence.
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([_pr_closes(refs=[_close_ref(101)])]),
        issue_states=_issue_states(_state_map(_issue_state())),
    )
    row = await _followup_row(db_path)
    assert row["status"] == "completed"
    assert "PR #1300" in row["resolution_notes"]
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1
    assert anns[0]["rationale"] == "issue-close (Closes #N)"


@pytest.mark.asyncio
async def test_issue_state_open_issue_is_not_a_match(pulse_root, db_path, monkeypatch, live_mode):
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([]),
        issue_states=_issue_states(_state_map(_issue_state(state="OPEN", reason=None))),
    )
    assert (await _followup_row(db_path))["status"] == "pending"
    assert await _anns(db_path, target_kind="follow_up") == []


@pytest.mark.asyncio
async def test_issue_state_read_error_is_nonfatal(pulse_root, db_path, monkeypatch, live_mode):
    # The lane is stateless and re-runs every tick, so a failed read only
    # delays the observation: record the note, never wedge the pulse.
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    out = await _run(
        db_path, monkeypatch, gh=_gh([_pr()]), issue_states=_issue_states({}, error="gh down")
    )
    assert out["status"] == "ok"
    assert (await _followup_row(db_path))["status"] == "pending"
    assert await _anns(db_path, target_kind="follow_up") == []
    assert "issue_state_read_failed" in (await _runs(db_path))[0]["detail"]


@pytest.mark.asyncio
async def test_issue_state_no_posted_issue_skips_the_read(
    pulse_root, db_path, monkeypatch, live_mode
):
    await _seed_followup(db_path)  # no pending_issue_posts at all
    states = _issue_states({})
    out = await _run(db_path, monkeypatch, gh=_gh([_pr()]), issue_states=states)
    assert out["status"] == "ok"
    assert states.calls == []  # bounded set empty -> zero gh calls


@pytest.mark.asyncio
async def test_issue_state_only_queries_issues_of_open_followups(
    pulse_root, db_path, monkeypatch, live_mode
):
    await _seed_followup(db_path)
    await _seed_followup(db_path, fu_id="bbbb2222cccc3333dddd4444aaaa1111", status="completed")
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    await _seed_posted_issue(
        db_path, issue_number=102, source_ref="bbbb2222cccc3333dddd4444aaaa1111"
    )
    states = _issue_states({})
    await _run(db_path, monkeypatch, gh=_gh([_pr()]), issue_states=states)
    assert states.calls[0]["numbers"] == [101]  # 102's follow-up is already completed


async def _reopen_followup(db_path, fu_id=FU):
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            "UPDATE follow_ups SET status = 'pending', completed_at = NULL WHERE id = ?",
            (fu_id,),
        )
        await db.commit()


@pytest.mark.asyncio
async def test_issue_state_same_closure_after_pr_close_does_not_recomplete_reopened(
    pulse_root, db_path, monkeypatch, live_mode, default_branch_main
):
    # PR #1300 closes issue #101 and completes the follow_up; the owner
    # reopens the follow_up (missing work) but the issue stays closed. The
    # state lane must not re-complete it from that same closure — the PR
    # annotation sits under the PR number, so the guard has to be the
    # closure event recorded on the follow_up itself.
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([_pr_closes(1300, refs=[_close_ref(101)])]),
        issue_states=_issue_states({}),
    )
    row = await _followup_row(db_path)
    assert row["status"] == "completed"
    assert f"closes issue #101 (closed {MERGED_NEW})" in row["resolution_notes"]
    await _reopen_followup(db_path)
    states = _issue_states(_state_map(_issue_state(closed=MERGED_NEW)))
    await _run(db_path, monkeypatch, gh=_gh([]), issue_states=states)
    assert (await _followup_row(db_path))["status"] == "pending"  # not re-completed
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1  # only the PR-close 'applied' row; no issue-state row
    assert anns[0]["rationale"] == "issue-close (Closes #N)"


@pytest.mark.asyncio
async def test_issue_state_same_closure_after_pruning_does_not_recomplete_reopened(
    pulse_root, db_path, monkeypatch, live_mode, default_branch_main
):
    # Same as above, but retention has deleted every annotation: the
    # resolution_notes record is the only durable guard left, and it holds.
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([_pr_closes(1300, refs=[_close_ref(101)])]),
        issue_states=_issue_states({}),
    )
    await _reopen_followup(db_path)
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute("DELETE FROM repo_pulse_annotations")
        await db.commit()
    states = _issue_states(_state_map(_issue_state(closed=MERGED_NEW)))
    await _run(db_path, monkeypatch, gh=_gh([]), issue_states=states)
    assert (await _followup_row(db_path))["status"] == "pending"
    assert await _anns(db_path, target_kind="follow_up") == []


@pytest.mark.asyncio
async def test_issue_state_new_completed_closure_supersedes_not_planned_proposal(
    pulse_root, db_path, monkeypatch, live_mode
):
    # Monday: closed not planned -> proposal. The maintainer reopens the
    # issue, ships the fix, closes completed Wednesday: the new closure is a
    # distinct event and must take effect without waiting for retention to
    # prune the Monday proposal.
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([]),
        issue_states=_issue_states(_state_map(_issue_state(reason="NOT_PLANNED"))),
    )
    assert (await _followup_row(db_path))["status"] == "pending"
    wed = "2026-07-13T00:00:00Z"
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([]),
        issue_states=_issue_states(_state_map(_issue_state(reason="COMPLETED", closed=wed))),
    )
    row = await _followup_row(db_path)
    assert row["status"] == "completed"
    assert "issue #101" in row["resolution_notes"] and wed in row["resolution_notes"]
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1  # Monday proposal superseded, not blocking
    assert anns[0]["status"] == "applied"
    assert anns[0]["rationale"] == "issue-state (closed as completed)"
    assert anns[0]["pr_merged_at"] == wed


@pytest.mark.asyncio
async def test_issue_state_reopen_then_reclose_only_newer_closure_recompletes(
    pulse_root, db_path, monkeypatch, live_mode
):
    # Hand-closed completed Monday absorbs; reopening the follow_up must
    # not be undone by that same Monday closure, but a Wednesday reclose of
    # the issue is new evidence and completes it again.
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    mon = _issue_states(_state_map(_issue_state()))  # closed 2026-07-11
    await _run(db_path, monkeypatch, gh=_gh([]), issue_states=mon)
    assert (await _followup_row(db_path))["status"] == "completed"
    await _reopen_followup(db_path)
    await _run(db_path, monkeypatch, gh=_gh([]), issue_states=mon)
    assert (await _followup_row(db_path))["status"] == "pending"  # same closure: no-op
    wed = "2026-07-13T00:00:00Z"
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([]),
        issue_states=_issue_states(_state_map(_issue_state(closed=wed))),
    )
    row = await _followup_row(db_path)
    assert row["status"] == "completed"  # distinct Wednesday closure: absorbed
    assert wed in row["resolution_notes"]
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1
    assert anns[0]["pr_merged_at"] == wed


@pytest.mark.asyncio
async def test_issue_state_open_issue_supersedes_earlier_proposal(
    pulse_root, db_path, monkeypatch, live_mode
):
    # A not-planned proposal goes stale the moment the issue reopens: it is
    # superseded, and a later completed closure still takes effect.
    await _seed_followup(db_path)
    await _seed_posted_issue(db_path, issue_number=101, source_ref=FU)
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([]),
        issue_states=_issue_states(_state_map(_issue_state(reason="NOT_PLANNED"))),
    )
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([]),
        issue_states=_issue_states(_state_map(_issue_state(state="OPEN", reason=None))),
    )
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1
    assert anns[0]["status"] == "superseded"
    assert anns[0]["resolution_ref"] == "issue_reopened"
    wed = "2026-07-13T00:00:00Z"
    await _run(
        db_path,
        monkeypatch,
        gh=_gh([]),
        issue_states=_issue_states(_state_map(_issue_state(closed=wed))),
    )
    assert (await _followup_row(db_path))["status"] == "completed"


@pytest.mark.asyncio
async def test_followup_proposal_confirmed_when_completed_with_pr(
    pulse_root, db_path, monkeypatch, live_mode
):
    """A follow_up-target proposal → confirmed once the follow_up completes with
    evidence naming the same PR (the follow-up reconcile mapping)."""
    await _seed_followup(db_path)
    await _run(db_path, monkeypatch, gh=_gh([_pr(number=1080, body=f"see {FU}")]))
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            "UPDATE follow_ups SET status='completed', "
            "resolution_notes='done via PR #1080' WHERE id=?",
            (FU,),
        )
        await db.commit()
    await _run(
        db_path, monkeypatch, gh=_gh([_pr(number=1081, body="unrelated", merged=MERGED_NEXT)])
    )
    anns = await _anns(db_path, target_kind="follow_up")
    assert anns[0]["status"] == "confirmed"


@pytest.mark.asyncio
async def test_followup_absorb_and_annotation_are_atomic(
    pulse_root, db_path, monkeypatch, live_mode
):
    """The absorb + its 'applied' annotation commit in ONE transaction, so even
    if the end-of-run _record_run never lands, the completed follow_up still has
    its audit annotation — no orphaned completion (Codex P1)."""

    async def _never_lands(*a, **kw):
        return False  # simulate record_run not committing (crash/failure window)

    await _seed_followup(db_path)
    monkeypatch.setattr(rpw, "_record_run", _never_lands)
    await _run(db_path, monkeypatch, gh=_gh([_pr(body=f"Follow-up: {FU}")]))
    # both persisted by the atomic absorb, independent of the failed _record_run
    assert (await _followup_row(db_path))["status"] == "completed"
    anns = await _anns(db_path, target_kind="follow_up")
    assert len(anns) == 1
    assert anns[0]["status"] == "applied"


# ── Open-PR lane (session-manager PR-4c) ────────────────────────────────────


def _openpr(number=1379, updated="2026-08-01T00:00:00Z"):
    return {
        "number": number,
        "title": "t",
        "url": f"https://x/pull/{number}",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "updatedAt": updated,
        "author": {"login": "human", "is_bot": False},
    }


@pytest.mark.asyncio
async def test_open_pr_lane_writes_snapshot(pulse_root, db_path, monkeypatch, live_mode):
    open_gh = _open_gh([_openpr(1379), _openpr(1223)])
    await _run(db_path, monkeypatch, gh=_gh([_pr()]), open_gh=open_gh)
    cache = pulse_root / "open_prs.json"
    assert cache.exists()
    data = json.loads(cache.read_text())
    assert {p["number"] for p in data["prs"]} == {1379, 1223}
    assert data["repo"] == "owner/repo"
    assert data["computed_at"]  # stamped for the hook's freshness TTL
    assert open_gh.calls  # the lane actually fetched


@pytest.mark.asyncio
async def test_open_pr_lane_disabled_writes_no_snapshot(
    pulse_root, db_path, monkeypatch, live_mode
):
    monkeypatch.setattr(rpw, "load_config", lambda: dict(DEFAULTS, open_pr_enabled=False))
    open_gh = _open_gh([_openpr()])
    await _run(db_path, monkeypatch, gh=_gh([_pr()]), open_gh=open_gh)
    assert not (pulse_root / "open_prs.json").exists()
    assert not open_gh.calls  # lane skipped before any fetch


@pytest.mark.asyncio
async def test_open_pr_lane_failure_keeps_merged_lane_and_records(
    pulse_root, db_path, monkeypatch, live_mode
):
    # A gh failure in the open-PR lane must NOT skip the merged lanes or _record_run.
    open_gh = _open_gh([], error="HTTP 502")
    await _run(db_path, monkeypatch, gh=_gh([_pr(body="no marker")]), open_gh=open_gh)
    runs = await _runs(db_path)
    assert runs, "merged lane must still record a run row despite the open-PR failure"
    assert not (pulse_root / "open_prs.json").exists()  # no cache written on error
    assert any("open_pr_lane" in (r.get("detail") or "") for r in runs)
