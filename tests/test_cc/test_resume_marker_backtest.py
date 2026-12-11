"""The done-marker backtest: snapshot semantics, the read-only database and scoring. Every row and transcript here is synthetic."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import aiosqlite
import pytest

from genesis.cc.resume_marker import backtest, judges, sweep
from genesis.db.schema import create_all_tables

CUT = datetime(2026, 11, 28, 16, 0, tzinfo=UTC)
BEFORE, AFTER = "2026-11-28T15:00:00+00:00", "2026-11-28T17:00:00+00:00"


async def _seed(path):
    async with aiosqlite.connect(str(path)) as db:
        await create_all_tables(db)
        await db.execute(
            "INSERT INTO session_charters (session_id, mission, origin_prompt, created_at) "
            "VALUES ('s', 'ship it', 'please ship it', ?)",
            (BEFORE,),
        )
        rows = [
            ("r1", "done before the cut", "done", BEFORE, BEFORE),
            ("r2", "resolved after the cut", "done", BEFORE, AFTER),
            ("r3", "created after the cut", "open", AFTER, AFTER),
        ]
        for rid, text, status, created, updated in rows:
            await db.execute(
                "INSERT INTO session_ledger (id, session_id, text, status, created_at, "
                "updated_at) VALUES (?, 's', ?, ?, ?, ?)",
                (rid, text, status, created, updated),
            )
        await db.commit()


async def test_snapshot_semantics_through_a_read_only_connection(tmp_path):
    path = tmp_path / "g.db"
    await _seed(path)
    async with aiosqlite.connect(f"file:{path}?mode=ro", uri=True) as ro:
        ctx = await sweep.session_context(ro, "s", CUT.isoformat())
        with pytest.raises(aiosqlite.OperationalError):
            await ro.execute("DELETE FROM session_ledger")
    assert ctx["mission"] == "ship it"
    assert ctx["ledger"] == [
        {"text": "done before the cut", "status": "done"},
        {"text": "resolved after the cut", "status": "open(at snapshot)"},
    ]
    async with aiosqlite.connect(str(path)) as db:  # production: no cutoff
        now = await sweep.session_context(db, "s")
    assert [r["status"] for r in now["ledger"]] == ["done", "done", "open"]


class _Recorder:
    """Stands in for the judge transport; records each prompt and answers NOT_DONE."""

    def __init__(self):
        self.prompts = []

    async def __call__(self, site, model, prompt, parser):
        self.prompts.append(prompt)
        return parser(json.dumps({"verdict": "NOT_DONE", "confidence": "high", "reason": "r"})), "m", ""


async def test_run_judges_at_the_snapshot_and_cuts_the_transcript(tmp_path):
    path = tmp_path / "g.db"
    await _seed(path)
    folder = tmp_path / "projects"
    folder.mkdir()
    rows = [
        {"type": "user", "timestamp": BEFORE, "message": {"content": "ship it"}},
        {"type": "assistant", "timestamp": BEFORE, "message": {"content": "on it"}},
        {"type": "assistant", "timestamp": AFTER, "message": {"content": "LATE-ENTRY"}},
    ]
    (folder / "s.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    stub = _Recorder()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(judges, "_call", stub)
        async with aiosqlite.connect(f"file:{path}?mode=ro", uri=True) as ro:
            out = await backtest.run(ro, ["s", "gone"], folder=folder, cutoff=CUT)
    assert out["gone"] is None
    # An open row is weighed by the judges, not vetoed: they see it as it stood at the cut.
    assert out["s"].verdict == "NOT_DONE" and out["s"].veto is None and stub.prompts
    assert "[open(at snapshot)] resolved after the cut" in stub.prompts[0]
    assert "LATE-ENTRY" not in stub.prompts[0]  # entries after the cut are dropped


def test_label_sets_and_the_owner_override():
    ids = ["wrong1", "amb1", "nd1", "done1", "both1", "e38e8d08-x", "unlabelled"]
    audit = [
        {"id": "wrong1", "verdict": "WRONG"},
        {"id": "amb1", "verdict": "AMBIGUOUS"},
        {"id": "done1", "verdict": "CORRECT_DONE"},
    ]
    a = [
        {"id": "nd1", "label": "NOT_DONE"},
        {"id": "both1", "label": "DONE"},
        {"id": "e38e8d08-x", "label": "NOT_DONE"},
    ]
    b = [{"id": "nd1", "verdict": "NO"}, {"id": "both1", "verdict": "YES"}]
    b.append({"id": "e38e8d08-x", "verdict": "NO"})
    must_not, should = backtest.label_sets(ids, audit, a, b, ["e38e8d08"])
    assert must_not == {"wrong1", "amb1", "nd1"}
    assert should == {"done1", "both1", "e38e8d08-x"}


def test_score_counts_wrong_marks_and_reports_a_wilson_bound():
    result = backtest.score({"done1", "nd1", "x"}, {"nd1"}, {"done1", "both1"})
    assert result["wrong_marks"] == ["nd1"] and not result["passed"]
    assert result["wrong_rate"] == pytest.approx(1 / 2, abs=1e-3)  # of the 2 labelled marks
    assert result["recall_counts"] == [1, 2] and result["unlabelled_marks"] == ["x"]
    done = {f"d{i}" for i in range(10)}
    clean = backtest.score(done, {"nd1"}, done)
    assert clean["passed"] and clean["precision"] == 1.0 and clean["labelled_marks"] == 10
    assert clean["precision_wilson_lower_95"] == pytest.approx(0.7225, abs=1e-3)
    assert backtest.wilson_lower(0, 0) is None


def test_unlabelled_marks_never_raise_precision():
    only_unknown = backtest.score({"u1", "u2"}, set(), set())
    assert only_unknown["precision"] is None and only_unknown["precision_wilson_lower_95"] is None
    assert only_unknown["unlabelled_marks"] == ["u1", "u2"] and only_unknown["labelled_marks"] == 0
    one = backtest.score({"done1"}, set(), {"done1"})
    padded = backtest.score({"done1"} | {f"u{i}" for i in range(20)}, set(), {"done1"})
    assert padded["precision_wilson_lower_95"] == one["precision_wilson_lower_95"]
