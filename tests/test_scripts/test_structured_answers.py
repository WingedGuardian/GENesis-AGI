"""Structured-answer capture into ``ruling_candidates`` (memory spec Amendment A, PR 2a).

Fake questions and answers only: real transcript content is private.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from tests.conftest import private_module

REPO = Path(__file__).resolve().parents[2]
SA_PATH = REPO / "scripts" / "structured_answers.py"
BACKFILL = REPO / "scripts" / "backfill_structured_answers.py"


@pytest.fixture
def sa():
    return private_module("structured_answers", SA_PATH)


@pytest.fixture
def db(tmp_path):
    from genesis.db.schema._tables import TABLES

    path = tmp_path / "genesis.db"
    conn = sqlite3.connect(path)
    conn.execute(TABLES["ruling_candidates"])
    conn.commit()
    conn.close()
    return path


def _q(question, labels, multi=False, header="Hdr"):
    return {
        "question": question,
        "header": header,
        "options": [{"label": lab, "description": f"about {lab}"} for lab in labels],
        "multiSelect": multi,
    }


def _record(questions, answers, *, tid="toolu_fake1", annotations=None, **over):
    rec = {
        "type": "user",
        "uuid": "u-1",
        "timestamp": "2026-11-28T15:00:00.000Z",
        "sessionId": "sess-a",
        "cwd": "/work/repo",
        "gitBranch": "main",
        "version": "2.1.299",
        "entrypoint": "cli",
        "isSidechain": False,
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tid, "content": "answered"}],
        },
        "toolUseResult": {
            "questions": questions,
            "answers": answers,
            "annotations": annotations or {},
        },
    }
    rec.update(over)
    return rec


def _rows(sa, rec):
    return sa.candidates_from_record(rec, session_hint="hint")


# ── parsing ────────────────────────────────────────────────────────────────


def test_exact_label_is_chosen_with_no_free_text(sa):
    rows = _rows(sa, _record([_q("Which way?", ["Left", "Right"])], {"Which way?": "Right"}))
    assert len(rows) == 1
    r = rows[0]
    assert r["chosen"] == ["Right"] and r["free_text"] is None
    assert r["tool_use_id"] == "toolu_fake1" and r["question_index"] == 0
    assert r["session_id"] == "sess-a" and r["entry_uuid"] == "u-1"
    assert r["entrypoint"] == "cli" and r["cc_version"] == "2.1.299"


def test_free_text_is_kept_verbatim(sa):
    rows = _rows(
        sa, _record([_q("Which way?", ["Left", "Right"])], {"Which way?": "2. neither, go up"})
    )
    assert rows[0]["chosen"] == [] and rows[0]["free_text"] == "2. neither, go up"
    assert rows[0]["answer"] == "2. neither, go up"


def test_multi_select_splits_labels_containing_commas(sa):
    q = _q("Pick", ["Red", "Blue", "Red, dark"], multi=True)  # shorter label first: longest must still win
    rows = _rows(sa, _record([q], {"Pick": "Red, dark, Blue"}))
    assert rows[0]["chosen"] == ["Red, dark", "Blue"] and rows[0]["free_text"] is None


def test_multi_select_remainder_is_free_text(sa):
    q = _q("Pick", ["Red", "Blue"], multi=True)
    rows = _rows(sa, _record([q], {"Pick": "Blue, something else"}))
    assert rows[0]["chosen"] == ["Blue"] and rows[0]["free_text"] == "something else"


def test_annotations_are_kept_per_question(sa):
    rec = _record(
        [_q("Which way?", ["Left", "Right"])],
        {"Which way?": "Left"},
        annotations={"Which way?": {"notes": "only for this PR"}},
    )
    assert _rows(sa, rec)[0]["notes"] == {"notes": "only for this PR"}


def test_unanswered_question_writes_nothing_but_answered_sibling_does(sa):
    rec = _record([_q("A?", ["x"]), _q("B?", ["y"])], {"B?": "y"})
    rows = _rows(sa, rec)
    assert [(r["question"], r["question_index"]) for r in rows] == [("B?", 1)]


@pytest.mark.parametrize(
    "over",
    [
        {"isSidechain": True},
        {"entrypoint": "sdk-cli"},
        {"entrypoint": None},
        {"toolUseResult": "Error: the user declined"},
        {"toolUseResult": {"questions": []}},
    ],
)
def test_records_that_are_not_owner_answers_yield_nothing(sa, over):
    rec = _record([_q("A?", ["x"])], {"A?": "x"}, **over)
    assert _rows(sa, rec) == []


def test_duplicate_question_text_in_one_call_writes_one_row(sa):
    rec = _record([_q("Same?", ["x"]), _q("Same?", ["y"])], {"Same?": "x"})
    rows = _rows(sa, rec)
    assert len(rows) == 1 and rows[0]["question_index"] == 0


def test_session_id_falls_back_to_hint(sa):
    rec = _record([_q("A?", ["x"])], {"A?": "x"})
    del rec["sessionId"]
    assert _rows(sa, rec)[0]["session_id"] == "hint"


def test_anchors_come_from_question_and_answer(sa):
    rec = _record(
        [_q("Merge #5054 now?", ["Yes"])], {"Merge #5054 now?": "yes, and scripts/foo.py too"}
    )
    names = [a[0] for a in _rows(sa, rec)[0]["anchors"]]
    # a number may be an issue: stored unresolved, never asserted to be a PR
    assert "ref#5054" in names and "pr#5054" not in names and "scripts/foo.py" in names


# ── reading a transcript file ──────────────────────────────────────────────


def _write_transcript(path, records, tail=""):
    path.write_text("".join(json.dumps(r) + "\n" for r in records) + tail)


def test_scan_skips_malformed_and_cut_lines(sa, tmp_path):
    t = tmp_path / "s.jsonl"
    good = _record([_q("A?", ["x"])], {"A?": "x"})
    _write_transcript(t, [good], tail='{"toolUseResult": {"questions": [{"cut')
    t.write_text('not json "toolUseResult" "questions"\n' + t.read_text())
    rows, stats = sa.scan_file(t)
    assert len(rows) == 1 and stats["unparseable"] >= 1


def test_scan_counts_questions_without_answers_as_shape_drift(sa, tmp_path):
    t = tmp_path / "s.jsonl"
    rec = _record([_q("A?", ["x"])], {"A?": "x"})
    rec["toolUseResult"] = {"questions": [_q("A?", ["x"])], "answered": {"A?": "x"}}
    _write_transcript(t, [rec])
    rows, stats = sa.scan_file(t)
    assert rows == [] and stats["no_answers"] == 1


def test_scan_tail_window_reads_only_complete_lines(sa, tmp_path):
    t = tmp_path / "s.jsonl"
    early = _record([_q("Early?", ["x"])], {"Early?": "x"}, tid="toolu_early")
    middle = _record([_q("Middle?", ["x"])], {"Middle?": "x"}, tid="toolu_middle")
    late = _record([_q("Late?", ["x"])], {"Late?": "x"}, tid="toolu_late")
    # three records: reading from the start and dropping one line would still keep "middle"
    _write_transcript(t, [early, middle, late])
    window = len(json.dumps(late)) + 10
    rows, _ = sa.scan_file(t, max_bytes=window)
    assert [r["tool_use_id"] for r in rows] == ["toolu_late"]


def test_scan_hint_is_the_file_stem(sa, tmp_path):
    t = tmp_path / "sess-file.jsonl"
    rec = _record([_q("A?", ["x"])], {"A?": "x"})
    del rec["sessionId"]
    _write_transcript(t, [rec])
    rows, _ = sa.scan_file(t)
    assert rows[0]["session_id"] == "sess-file"


# ── writing ────────────────────────────────────────────────────────────────


def _rows_in(db):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(r) for r in conn.execute("SELECT * FROM ruling_candidates ORDER BY question_index")
        ]
    finally:
        conn.close()


def test_insert_is_idempotent(sa, db):
    rows = _rows(sa, _record([_q("A?", ["x"]), _q("B?", ["y"])], {"A?": "x", "B?": "y"}))
    assert sa.insert(db, rows, source="hook", redaction="full") == 2
    assert sa.insert(db, rows, source="backfill", redaction="full") == 0
    stored = _rows_in(db)
    assert len(stored) == 2 and {r["source"] for r in stored} == {"hook"}
    assert json.loads(stored[0]["options_json"])[0]["label"] == "x"


def test_known_values_and_patterns_are_redacted_in_every_text_column(sa, db, monkeypatch):
    sv = sa._secret_values()
    monkeypatch.setattr(sv, "_pairs", [("hunter2-fake-value", "<secret:FAKE>")])
    token = "eyJhbGciOiJIUzI1NiJ9.e30." + "h" * 43
    secret = "hunter2-fake-value"
    q = _q(f"Use {secret}?", [f"Yes {secret}", "No"])
    q["header"] = f"H {secret}"
    rec = _record(
        [q],
        {f"Use {secret}?": f"Yes {secret}"},
        annotations={f"Use {secret}?": {"notes": f"Bearer {token}"}},
    )
    rows = _rows(sa, rec)
    # matched against the raw label BEFORE redaction, then stored redacted
    assert rows[0]["chosen"] == ["Yes <secret:FAKE>"] and rows[0]["free_text"] is None
    sa.insert(db, rows, source="hook", redaction="full")
    stored = _rows_in(db)[0]
    blob = json.dumps(stored)
    assert secret not in blob and token not in blob
    assert "<secret:FAKE>" in stored["question"] and "<secret:FAKE>" in stored["chosen_json"]


def test_insert_refuses_a_fenced_database(sa, db, monkeypatch):
    monkeypatch.setattr(sa, "_db_fenced", lambda _p: True)
    rows = _rows(sa, _record([_q("A?", ["x"])], {"A?": "x"}))
    assert sa.insert(db, rows, source="hook", redaction="full") is None
    assert _rows_in(db) == []


def test_missing_table_returns_none_and_says_so(sa, tmp_path, capsys):
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    rows = _rows(sa, _record([_q("A?", ["x"])], {"A?": "x"}))
    assert sa.insert(empty, rows, source="hook", redaction="full") is None
    assert "ruling_candidates" in capsys.readouterr().err


@pytest.mark.parametrize("pairs, expected", [([], "patterns_only"), ([("v", "<p>")], "full")])
def test_redaction_status_follows_the_values_redact_actually_uses(sa, monkeypatch, pairs, expected):
    # An empty load (loader failed, or no secrets file) must never read as full.
    monkeypatch.setattr(sa._secret_values(), "_pairs", pairs)
    assert sa.redaction_status() == expected


def test_insert_never_creates_a_missing_database(sa, tmp_path):
    missing = tmp_path / "absent.db"
    rows = _rows(sa, _record([_q("A?", ["x"])], {"A?": "x"}))
    assert sa.insert(missing, rows, source="hook", redaction="full") is None
    assert not missing.exists()


def test_insert_survives_an_unreadable_directory(sa, tmp_path, monkeypatch, capsys):
    db = tmp_path / "genesis.db"
    rows = _rows(sa, _record([_q("A?", ["x"])], {"A?": "x"}))

    def denied(self):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "is_file", denied)
    assert sa.insert(db, rows, source="hook", redaction="full") is None
    assert "not written" in capsys.readouterr().err


def test_insert_survives_a_file_that_is_not_a_database(sa, tmp_path, capsys):
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not a database at all " * 100)
    rows = _rows(sa, _record([_q("A?", ["x"])], {"A?": "x"}))
    assert sa.insert(junk, rows, source="hook", redaction="full") is None
    assert "not written" in capsys.readouterr().err


def test_redaction_column_rejects_unknown_values(sa, db):
    rows = _rows(sa, _record([_q("A?", ["x"])], {"A?": "x"}))
    with pytest.raises(ValueError):
        sa.insert(db, rows, source="hook", redaction="none")


# ── backfill ───────────────────────────────────────────────────────────────


def _projects(tmp_path):
    root = tmp_path / "projects"
    (root / "-proj-a" / "sub-agent-dir").mkdir(parents=True)
    (root / "-bench").mkdir()
    _write_transcript(
        root / "-proj-a" / "s1.jsonl", [_record([_q("A?", ["x"])], {"A?": "x"}, tid="toolu_a")]
    )
    _write_transcript(
        root / "-proj-a" / "sub-agent-dir" / "agent.jsonl",
        [_record([_q("S?", ["x"])], {"S?": "x"}, tid="toolu_sub")],
    )
    _write_transcript(
        root / "-bench" / "b.jsonl",
        [_record([_q("B?", ["x"])], {"B?": "x"}, tid="toolu_b", entrypoint="sdk-cli")],
    )
    return root


def _backfill(root, db, *extra, known_ok=True, monkeypatch=None, capsys=None):
    bf = private_module("backfill_structured_answers", BACKFILL)
    monkeypatch.setattr(bf.sa, "redaction_status", lambda: "full" if known_ok else "patterns_only")
    code = bf.main(["--projects-root", str(root), "--db", str(db), *extra])
    return code, capsys.readouterr().out


def test_backfill_dry_run_writes_nothing_and_counts(tmp_path, db, monkeypatch, capsys):
    root = _projects(tmp_path)
    code, out = _backfill(root, db, monkeypatch=monkeypatch, capsys=capsys)
    assert code == 0
    assert _rows_in(db) == []
    assert "candidates: 1" in out


def test_backfill_apply_reads_top_level_owner_transcripts_once(tmp_path, db, monkeypatch, capsys):
    root = _projects(tmp_path)
    assert _backfill(root, db, "--apply", monkeypatch=monkeypatch, capsys=capsys)[0] == 0
    assert _backfill(root, db, "--apply", monkeypatch=monkeypatch, capsys=capsys)[0] == 0
    stored = _rows_in(db)
    assert [r["tool_use_id"] for r in stored] == ["toolu_a"] and stored[0]["source"] == "backfill"


def test_backfill_apply_refused_when_known_values_fail(tmp_path, db, monkeypatch, capsys):
    root = _projects(tmp_path)
    code, _ = _backfill(root, db, "--apply", known_ok=False, monkeypatch=monkeypatch, capsys=capsys)
    assert code == 2 and _rows_in(db) == []
