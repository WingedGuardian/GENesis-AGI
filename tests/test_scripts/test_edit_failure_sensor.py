"""Tests for scripts/edit_failure_sensor.py — the Edit/Write outcome sensor.

The sensor recorded 0 failures in 25k rows over ~8 weeks (#1597): on current
Claude Code a failed Edit fires NO PostToolUse/PostToolUseFailure hook. Both
successes and failures ARE in the session transcript, so the sensor now scans it
on the Stop and SessionEnd events and records EVERY Edit/Write outcome (success=0
on is_error, else success=1) — one population, deduped by tool_use_id. These tests
pin that path against a real temp SQLite DB, using byte-real transcript-record
shapes (camelCase `sessionId`/`isSidechain`, as real records carry them; the
snake_case `session_id` belongs to the HOOK PAYLOAD, not to a record).

Fixture ids are synthetic, low-entropy ``toolu_`` values on purpose — these
fixtures may reach the public repo; a real high-entropy id both leaks an
identifier and can trip the detect-secrets floor.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "edit_failure_sensor.py"

# Mirror of the live schema (incl. the #1597 dedup column + unique index) so the
# INSERT OR IGNORE dedup path is exercised exactly as in production.
_SCHEMA = """
CREATE TABLE tool_call_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    tool_name TEXT NOT NULL,
    file_path TEXT,
    success INTEGER NOT NULL DEFAULT 1,
    error_snippet TEXT,
    timestamp TEXT NOT NULL,
    tool_use_id TEXT
);
CREATE UNIQUE INDEX idx_tco_tool_use_id ON tool_call_outcomes(tool_use_id);
"""


def _load_module():
    spec = importlib.util.spec_from_file_location("edit_failure_sensor", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def sensor_db(tmp_path):
    db_path = tmp_path / "genesis.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(_SCHEMA)
    conn.commit()
    conn.close()
    return db_path


def _rows(db_path):
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            "SELECT tool_name, file_path, success, error_snippet, tool_use_id "
            "FROM tool_call_outcomes ORDER BY id"
        )
        return cur.fetchall()
    finally:
        conn.close()


def _run_process(monkeypatch, db_path, payload):
    module = _load_module()
    monkeypatch.setattr(module, "_DB_PATH", db_path)
    module._process(payload)


# --- Transcript-fixture builders (byte-real shapes captured 2026-09-02) --------

_MISSING = object()


def _fresh_ts() -> str:
    """A run-time timestamp inside both retention windows (90d snippet / 180d row).

    A fixed calendar date silently expires out of those windows and the
    snippet/row assertions start failing on an unrelated clock change.
    Generating fresh timestamps also covers the subprocess cases, which
    cannot monkeypatch/freezing the in-process clock.
    """
    return datetime.now(UTC).isoformat()


def _tool_use(tid, name="Edit", file_path="/tmp/x.py", sidechain=False):
    return {
        "type": "assistant",
        "isSidechain": sidechain,
        # camelCase, as real transcript records carry it — the snake_case spelling
        # these fixtures used to carry is the HOOK PAYLOAD's, and using it here
        # hid a real provenance bug (Codex P2, PR #1616).
        "sessionId": "s1",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": tid,
                    "name": name,
                    "input": {"file_path": file_path, "old_string": "a", "new_string": "b"},
                }
            ]
        },
    }


def _tool_result(tid, is_error=_MISSING, text="String to replace not found in file.", sidechain=False):
    """is_error=_MISSING → a SUCCESS result (real successes omit the key entirely).
    Pass True/1/"true" for a failure, or False/"false" for an explicit success."""
    result = {"type": "tool_result", "tool_use_id": tid}
    if is_error is not _MISSING:
        result["is_error"] = is_error
    failure = is_error is True or is_error == 1 or (isinstance(is_error, str) and is_error.lower() == "true")
    result["content"] = (
        f"<tool_use_error>{text}</tool_use_error>" if failure else "The file has been updated."
    )
    rec = {
        "type": "user",
        "isSidechain": sidechain,
        "sessionId": "s1",  # see _tool_use — camelCase is the transcript's own field
        "timestamp": _fresh_ts(),  # within 90-day snippet retention window
        "message": {"content": [result]},
    }
    if failure:
        rec["toolUseResult"] = f"Error: {text}"
    return rec


def _write_transcript(tmp_path, records, name="transcript.jsonl"):
    path = tmp_path / name
    with path.open("w") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")
    return path


def _stop_payload(transcript_path):
    return {
        "hook_event_name": "Stop",
        "session_id": "s1",
        "transcript_path": str(transcript_path),
    }


# --- Stop outcome-scan path ---------------------------------------------------


class TestStopScan:
    def test_records_edit_failure(self, monkeypatch, sensor_db, tmp_path):
        """The key #1597 case: a real failed-Edit transcript pair → one success=0 row."""
        tp = _write_transcript(
            tmp_path,
            [_tool_use("toolu_fail01", file_path="/tmp/x.py"), _tool_result("toolu_fail01", is_error=True)],
        )
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        rows = _rows(sensor_db)
        assert len(rows) == 1
        tool_name, file_path, success, snippet, tid = rows[0]
        assert (tool_name, file_path, success, tid) == ("Edit", "/tmp/x.py", 0, "toolu_fail01")
        assert "String to replace not found" in snippet

    def test_naive_timestamp_does_not_abandon_the_batch(self, monkeypatch, sensor_db, tmp_path):
        """A timezone-less stamp parses naive; comparing it with the UTC-aware
        retention cutoffs raised TypeError (only ValueError was caught), so
        main() silently abandoned the ENTIRE batch — including valid rows
        after it — on every rescan. Normalize to aware UTC instead."""
        naive_failure = _tool_result("toolu_naive", is_error=True)
        naive_failure["timestamp"] = datetime.now(UTC).replace(tzinfo=None).isoformat()
        tp = _write_transcript(
            tmp_path,
            [
                _tool_use("toolu_naive", file_path="/tmp/naive.py"),
                naive_failure,
                _tool_use("toolu_after", file_path="/tmp/after.py"),
                _tool_result("toolu_after"),
            ],
        )
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        rows = _rows(sensor_db)
        assert [(r[4], r[2]) for r in rows] == [("toolu_naive", 0), ("toolu_after", 1)]
        assert "String to replace not found" in rows[0][3]

    def test_compact_iso_timestamp_is_stored_in_extended_form(
        self, monkeypatch, sensor_db, tmp_path
    ):
        """A compact-ISO stamp parses, does not abandon the batch, and is
        STORED in extended ISO form, never raw (#4725): the prune compares
        with SQLite datetime(), which rejects compact spellings such as
        20261212T120000Z that Python accepts, so a raw compact stamp would
        outlive every retention horizon. The compact stamp is derived from
        a fresh instant (see _fresh_ts) so the fixture cannot silently age
        out of the retention windows on an unrelated clock change."""
        instant = datetime.now(UTC).replace(microsecond=0)
        compact_ts = instant.strftime("%Y%m%dT%H%M%SZ")
        failure = _tool_result("toolu_compact", is_error=True, text="compact error")
        failure["timestamp"] = compact_ts
        tp = _write_transcript(
            tmp_path,
            [
                _tool_use("toolu_compact", file_path="/tmp/compact.py"),
                failure,
                _tool_use("toolu_after", file_path="/tmp/after.py"),
                _tool_result("toolu_after"),
            ],
        )
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        rows = _rows(sensor_db)
        assert [(r[4], r[2]) for r in rows] == [("toolu_compact", 0), ("toolu_after", 1)]
        assert "compact error" in rows[0][3]
        conn = sqlite3.connect(sensor_db)
        try:
            stored, sqlite_parsed = conn.execute(
                "SELECT timestamp, datetime(timestamp) "
                "FROM tool_call_outcomes WHERE tool_use_id = ?",
                ("toolu_compact",),
            ).fetchone()
        finally:
            conn.close()
        assert stored == instant.isoformat()
        assert sqlite_parsed is not None

    def test_records_edit_success(self, monkeypatch, sensor_db, tmp_path):
        """Success (is_error omitted) → success=1 row, tool_use_id set, no snippet."""
        tp = _write_transcript(
            tmp_path, [_tool_use("toolu_ok01", file_path="/tmp/ok.py"), _tool_result("toolu_ok01")]
        )
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        assert _rows(sensor_db) == [("Edit", "/tmp/ok.py", 1, None, "toolu_ok01")]

    def test_mixed_success_and_failure(self, monkeypatch, sensor_db, tmp_path):
        tp = _write_transcript(
            tmp_path,
            [
                _tool_use("toolu_s", name="Write", file_path="/tmp/s.py"),
                _tool_result("toolu_s"),
                _tool_use("toolu_f", file_path="/tmp/f.py"),
                _tool_result("toolu_f", is_error=True),
            ],
        )
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        rows = {r[4]: r[2] for r in _rows(sensor_db)}
        assert rows == {"toolu_s": 1, "toolu_f": 0}

    @pytest.mark.parametrize(
        "is_error,expected_success",
        [
            (True, 0),      # JSON bool
            (1, 0),         # numeric drift
            ("true", 0),    # string drift
            (False, 1),     # explicit success
            ("false", 1),   # string false must NOT read as failure
            (_MISSING, 1),  # real successes omit the key
        ],
    )
    def test_is_error_classification(self, monkeypatch, sensor_db, tmp_path, is_error, expected_success):
        tp = _write_transcript(
            tmp_path, [_tool_use("toolu_v"), _tool_result("toolu_v", is_error=is_error)]
        )
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        assert _rows(sensor_db)[0][2] == expected_success

    def test_idempotent_rescan(self, monkeypatch, sensor_db, tmp_path):
        """Stop re-fires every turn; re-scanning the same transcript stays stable."""
        tp = _write_transcript(
            tmp_path,
            [
                _tool_use("toolu_ok"), _tool_result("toolu_ok"),
                _tool_use("toolu_bad"), _tool_result("toolu_bad", is_error=True),
            ],
        )
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        assert len(_rows(sensor_db)) == 2

    def test_sidechain_skipped(self, monkeypatch, sensor_db, tmp_path):
        """v1 is main-session only — sub-agent (isSidechain) outcomes are skipped, both
        success and failure, so the base-rate population stays symmetric."""
        tp = _write_transcript(
            tmp_path,
            [
                _tool_use("toolu_ss", sidechain=True), _tool_result("toolu_ss", sidechain=True),
                _tool_use("toolu_sf", sidechain=True), _tool_result("toolu_sf", is_error=True, sidechain=True),
            ],
        )
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        assert _rows(sensor_db) == []

    def test_non_edit_write_ignored(self, monkeypatch, sensor_db, tmp_path):
        tp = _write_transcript(
            tmp_path,
            [
                _tool_use("toolu_b", name="Bash"), _tool_result("toolu_b"),
                _tool_use("toolu_bf", name="Bash"), _tool_result("toolu_bf", is_error=True),
            ],
        )
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        assert _rows(sensor_db) == []

    def test_far_apart_tool_use_and_result(self, monkeypatch, sensor_db, tmp_path):
        filler = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "x"}]}}]
        records = (
            [_tool_use("toolu_far", file_path="/tmp/f.py")]
            + filler * 50
            + [_tool_result("toolu_far", is_error=True)]
        )
        tp = _write_transcript(tmp_path, records)
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        rows = _rows(sensor_db)
        assert len(rows) == 1 and rows[0][4] == "toolu_far"

    def test_malformed_lines_skipped(self, monkeypatch, sensor_db, tmp_path):
        tp = tmp_path / "t.jsonl"
        with tp.open("w") as fh:
            fh.write("{not json\n")
            fh.write(json.dumps(_tool_use("toolu_ok")) + "\n")
            fh.write("\n")  # blank line
            fh.write(json.dumps(_tool_result("toolu_ok", is_error=True)) + "\n")
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        rows = _rows(sensor_db)
        assert len(rows) == 1 and rows[0][4] == "toolu_ok"

    def test_error_snippet_capped_at_200(self, monkeypatch, sensor_db, tmp_path):
        tp = _write_transcript(
            tmp_path, [_tool_use("toolu_long"), _tool_result("toolu_long", is_error=True, text="x" * 500)]
        )
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        assert len(_rows(sensor_db)[0][3]) == 200

    def test_scrub_failure_withholds_snippet_but_records_the_row(
        self, monkeypatch, sensor_db, tmp_path
    ):
        """The scrubber is reached lazily at call time, guarded: if it (or
        its import) fails, the failure row is still recorded with NO snippet
        -- unscrubbed text is never stored as a fallback."""
        from genesis.transcript_analytics import scrub

        def _boom(_text):
            raise RuntimeError("scrub unavailable")

        monkeypatch.setattr(scrub, "scrub_text", _boom)
        tp = _write_transcript(
            tmp_path,
            [
                _tool_use("toolu_noscrub", file_path="/tmp/noscrub.py"),
                _tool_result("toolu_noscrub", is_error=True, text="do not store this raw"),
            ],
        )
        _run_process(monkeypatch, sensor_db, _stop_payload(tp))
        assert _rows(sensor_db) == [("Edit", "/tmp/noscrub.py", 0, None, "toolu_noscrub")]

    def test_missing_transcript_path_no_rows(self, monkeypatch, sensor_db):
        _run_process(monkeypatch, sensor_db, {"hook_event_name": "Stop", "session_id": "s1"})
        assert _rows(sensor_db) == []

    def test_nonexistent_transcript_no_crash(self, monkeypatch, sensor_db, tmp_path):
        _run_process(monkeypatch, sensor_db, _stop_payload(tmp_path / "nope.jsonl"))
        assert _rows(sensor_db) == []


class TestNonScanEventsIgnored:
    """The sensor is Stop-only now; a stray PostToolUse payload must record nothing."""

    def test_post_tool_use_payload_ignored(self, monkeypatch, sensor_db):
        _run_process(
            monkeypatch,
            sensor_db,
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "Edit",
                "session_id": "s2",
                "tool_input": {"file_path": "/tmp/a.py"},
                "tool_response": {"filePath": "/tmp/a.py"},
            },
        )
        assert _rows(sensor_db) == []

    def test_session_end_also_scans(self, monkeypatch, sensor_db, tmp_path):
        """SessionEnd is an accepted fallback trigger (also carries transcript_path)."""
        tp = _write_transcript(
            tmp_path, [_tool_use("toolu_se"), _tool_result("toolu_se", is_error=True)]
        )
        _run_process(
            monkeypatch,
            sensor_db,
            {"hook_event_name": "SessionEnd", "session_id": "s1", "transcript_path": str(tp)},
        )
        assert len(_rows(sensor_db)) == 1


# --- Subprocess E2E (drive the real script over stdin, as CC does) ------------


class TestSubprocessEndToEnd:
    def test_stop_scan_via_stdin(self, sensor_db, tmp_path):
        tp = _write_transcript(
            tmp_path,
            [
                _tool_use("toolu_e2eok", file_path="/tmp/ok.py"), _tool_result("toolu_e2eok"),
                _tool_use("toolu_e2ebad", file_path="/tmp/bad.py"),
                _tool_result("toolu_e2ebad", is_error=True),
            ],
        )
        payload = json.dumps(_stop_payload(tp))
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
            env={"GENESIS_DB_PATH": str(sensor_db), "PATH": "/usr/bin:/bin"},
        )
        assert result.returncode == 0
        rows = {r[4]: r[2] for r in _rows(sensor_db)}
        assert rows == {"toolu_e2eok": 1, "toolu_e2ebad": 0}

    def test_malformed_stdin_never_raises(self, sensor_db):
        result = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input="{not json",
            capture_output=True,
            text=True,
            timeout=30,
            env={"GENESIS_DB_PATH": str(sensor_db), "PATH": "/usr/bin:/bin"},
        )
        assert result.returncode == 0
        assert _rows(sensor_db) == []


class TestSoftFailureFallback:
    """A tool_result that omits `is_error` but says it failed IS a failure.

    The predecessor sensor keyed on these phrasings because it had no flag to
    read at all. Dropping them made correctness depend on one payload field
    never changing shape — the exact class of blindness #1597 was, where a hook
    that never fired left the sensor at 0 failures in 25k rows.

    MEASURED over this install's 1,463 transcripts, 13,135 paired Edit/Write
    results: of the 373 carrying `is_error=True`, 138 also match a marker (so
    the markers are a SUBSET of the flag, never a replacement); of the 12,762
    WITHOUT the flag, 0 match any marker. The fallback changes nothing on real
    traffic — which is exactly what a defensive fallback should cost.
    """

    @pytest.mark.parametrize(
        "text",
        [
            "old_string not found in file",
            "String to replace not found in file.",
            "old_string is not unique in the file",
            "The file was not modified — no changes were made",
            "old_string and new_string are the same",
        ],
    )
    def test_a_soft_failure_without_the_flag_is_recorded_as_a_failure(
        self, tmp_path, monkeypatch, sensor_db, text
    ):
        db = sensor_db
        rec = {
            "type": "user",
            "isSidechain": False,
            "session_id": "s1",
            "timestamp": _fresh_ts(),
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_soft", "content": text}
                ]
            },
        }
        tp = _write_transcript(tmp_path, [_tool_use("toolu_soft"), rec])
        _run_process(monkeypatch, db, _stop_payload(tp))
        rows = _rows(db)
        assert len(rows) == 1, rows
        assert rows[0][2] == 0, f"soft failure recorded as success: {rows[0]}"
        assert text[:20] in (rows[0][3] or ""), "the failure text must be kept"

    def test_an_ordinary_success_is_still_a_success(self, tmp_path, monkeypatch, sensor_db):
        """CONTROL, and the one that matters most: the real success payload is a
        file snippet, so a fallback keyed on loose words would flip 12,762
        results at a stroke."""
        db = sensor_db
        tp = _write_transcript(
            tmp_path, [_tool_use("toolu_ok"), _tool_result("toolu_ok")]
        )
        _run_process(monkeypatch, db, _stop_payload(tp))
        rows = _rows(db)
        assert len(rows) == 1 and rows[0][2] == 1, rows

    def test_a_success_whose_snippet_MENTIONS_an_error_is_still_a_success(
        self, tmp_path, monkeypatch, sensor_db
    ):
        """A successful Edit's result contains a snippet of the edited FILE. That
        is why the predecessor's bare `Error:` marker is not carried over: source
        and log text contain it constantly, and a specific phrasing cannot be
        typed by accident the way that word can."""
        db = sensor_db
        rec = {
            "type": "user",
            "isSidechain": False,
            "session_id": "s1",
            "timestamp": _fresh_ts(),
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_snip",
                        "content": (
                            "The file has been updated:\n"
                            '    logger.error("Error: could not reach the provider")'
                        ),
                    }
                ]
            },
        }
        tp = _write_transcript(tmp_path, [_tool_use("toolu_snip"), rec])
        _run_process(monkeypatch, db, _stop_payload(tp))
        rows = _rows(db)
        assert len(rows) == 1 and rows[0][2] == 1, rows

    def test_the_explicit_flag_still_wins_over_a_clean_body(self, tmp_path, monkeypatch, sensor_db):
        """The flag is primary; the markers are the fallback, not a replacement."""
        db = sensor_db
        rec = {
            "type": "user",
            "isSidechain": False,
            "session_id": "s1",
            "timestamp": _fresh_ts(),
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_flag",
                        "is_error": True,
                        "content": "something went wrong in a way nobody phrased",
                    }
                ]
            },
        }
        tp = _write_transcript(tmp_path, [_tool_use("toolu_flag"), rec])
        _run_process(monkeypatch, db, _stop_payload(tp))
        rows = _rows(db)
        assert len(rows) == 1 and rows[0][2] == 0, rows


class TestTheScanCutoffLosesNothing:
    """The tail window must not orphan a result whose tool_use straddles it.

    The cutoff only ever moves FORWARD, so a call skipped once for want of its
    paired `tool_use` is skipped on every later Stop too — the outcome is gone
    for good, not merely deferred. Two ways that happened:

      * a `tool_use` record LARGER than the window: the seek lands inside it and
        the partial-line discard removes it, while its `tool_result` remains;
      * an exact line-boundary cutoff: `readline()` then discarded a COMPLETE
        first record rather than a partial one.

    Exercised against a SHRUNK window rather than a real 25 MB transcript. The
    bound is the mechanism; building 25 MB per test to prove it would be a
    quarter of a gigabyte across this class for no extra coverage.
    """

    @staticmethod
    def _module_with_window(monkeypatch, db_path, window):
        module = _load_module()
        monkeypatch.setattr(module, "_DB_PATH", db_path)
        monkeypatch.setattr(module, "_MAX_SCAN_BYTES", window)
        return module

    def test_a_tool_use_larger_than_the_window_is_still_paired(
        self, tmp_path, monkeypatch, sensor_db
    ):
        huge = _tool_use("toolu_huge")
        huge["message"]["content"][0]["input"]["new_string"] = "x" * 4000
        records = [huge, _tool_result("toolu_huge", is_error=True)]
        tp = _write_transcript(tmp_path, records)
        assert tp.stat().st_size > 4000

        module = self._module_with_window(monkeypatch, sensor_db, 500)
        module._process(_stop_payload(tp))

        rows = _rows(sensor_db)
        assert len(rows) == 1, (
            "the result was orphaned by the cutoff and would never be recorded "
            f"on any later scan either: {rows}"
        )
        assert rows[0][2] == 0 and rows[0][4] == "toolu_huge"

    def test_a_cutoff_landing_on_a_line_boundary_keeps_that_line(
        self, tmp_path, monkeypatch, sensor_db
    ):
        """The off-by-one, isolated: the window is sized to the exact byte length
        of the trailing records, so its start IS a line boundary."""
        records = [_tool_use("toolu_edge"), _tool_result("toolu_edge", is_error=True)]
        tail_bytes = sum(len(json.dumps(r)) + 1 for r in records)
        padding = {"type": "user", "isSidechain": False, "message": {"content": []}}
        full = tmp_path / "padded.jsonl"
        with full.open("w") as fh:
            for _ in range(20):
                fh.write(json.dumps(padding) + "\n")
            for rec in records:
                fh.write(json.dumps(rec) + "\n")

        module = self._module_with_window(monkeypatch, sensor_db, tail_bytes)
        module._process(_stop_payload(full))

        rows = _rows(sensor_db)
        assert len(rows) == 1, f"a complete record on the cutoff was discarded: {rows}"
        assert rows[0][4] == "toolu_edge"

    def test_an_untruncated_transcript_takes_no_recovery_pass(
        self, tmp_path, monkeypatch, sensor_db
    ):
        """CONTROL. The recovery pass reads a second window; it must not run for
        the ordinary case, which is every transcript under the bound."""
        records = [_tool_use("toolu_small"), _tool_result("toolu_small", is_error=True)]
        tp = _write_transcript(tmp_path, records)
        module = self._module_with_window(monkeypatch, sensor_db, 10_000_000)
        calls = []
        real = module._recover_earlier_tool_uses
        monkeypatch.setattr(
            module,
            "_recover_earlier_tool_uses",
            lambda *a, **kw: calls.append(a) or real(*a, **kw),
        )
        module._process(_stop_payload(tp))
        assert calls == [], "recovery ran on an untruncated transcript"
        assert len(_rows(sensor_db)) == 1


# --- Session provenance -------------------------------------------------------


def _session_ids(db_path):
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute("SELECT session_id FROM tool_call_outcomes ORDER BY id")
        return [row[0] for row in cur.fetchall()]
    finally:
        conn.close()


class TestSessionProvenance:
    """The row must name the session the tool call actually happened in.

    Reading only the snake_case ``session_id`` stored NULL for most rows and a
    wrong id for much of the rest (Codex P2, PR #1616). MEASURED 2026-09-08 over
    every record in all 1,093 transcripts in this install's CC project transcript
    dir (``~/.claude/projects/<project-slug>/``) — 155,023 tool_result-bearing:
    ``sessionId`` present on 155,023 (100.0%), ``session_id`` on 68,828 (44.4%),
    the two disagreeing on 42,451 (27.4%). Against the CONTAINING FILE's id,
    ``sessionId`` agrees on 93.1% and ``session_id`` on 17.0% — which orders the
    three sources but is a consistency check, not independent validation, since
    CC writes the filename and the stamp both.

    The order under test is therefore: record ``sessionId`` -> hook payload ->
    record ``session_id`` LAST.
    """

    def test_the_records_own_sessionId_is_recorded(self, tmp_path, monkeypatch, sensor_db):
        records = [_tool_use("toolu_prov1"), _tool_result("toolu_prov1", is_error=True)]
        tp = _write_transcript(tmp_path, records)
        payload = _stop_payload(tp)
        payload["session_id"] = "scanning-session"  # the hook payload disagrees
        _run_process(monkeypatch, sensor_db, payload)
        assert _session_ids(sensor_db) == ["s1"], "the record's own sessionId must win"

    def test_a_record_carrying_only_snake_case_still_resolves(
        self, tmp_path, monkeypatch, sensor_db
    ):
        """MEASURED 0/155,023 real records lack the camelCase id — this branch is
        DEFENSIVE, not observed. (An earlier version of this docstring claimed
        7.1%, which was the snake_case ABSENCE rate restated as if it were the
        camelCase one.) Pinned so a CC payload change that drops ``sessionId``
        degrades through the payload to this field rather than to NULL.

        The payload is deliberately stripped here: it OUTRANKS this field, so
        leaving it in would exercise the payload branch and never reach the one
        this test is named for."""
        use = _tool_use("toolu_prov2")
        res = _tool_result("toolu_prov2", is_error=True)
        for rec in (use, res):
            rec.pop("sessionId")
            rec["session_id"] = "snake-only"
        tp = _write_transcript(tmp_path, [use, res])
        payload = _stop_payload(tp)
        payload.pop("session_id")
        _run_process(monkeypatch, sensor_db, payload)
        assert _session_ids(sensor_db) == ["snake-only"]

    def test_the_hook_payload_outranks_the_records_snake_case_field(
        self, tmp_path, monkeypatch, sensor_db
    ):
        """The ordering SHOULD-FIX. ``rec['session_id']`` names the containing
        transcript on only 26,377/155,023 records (17.0%); the payload names the
        session whose transcript this IS, so it is right for anything the live
        file owns. Preferring the record's snake field would downgrade provenance
        on exactly the payload-drift path the fallback exists for."""
        use = _tool_use("toolu_prov4")
        res = _tool_result("toolu_prov4", is_error=True)
        for rec in (use, res):
            rec.pop("sessionId")
            rec["session_id"] = "the-weakest-source"
        tp = _write_transcript(tmp_path, [use, res])
        payload = _stop_payload(tp)
        payload["session_id"] = "owns-this-transcript"
        _run_process(monkeypatch, sensor_db, payload)
        assert _session_ids(sensor_db) == ["owns-this-transcript"]

    def test_a_record_with_no_id_at_all_falls_back_to_the_hook_payload(
        self, tmp_path, monkeypatch, sensor_db
    ):
        use = _tool_use("toolu_prov3")
        res = _tool_result("toolu_prov3", is_error=True)
        for rec in (use, res):
            rec.pop("sessionId")
        tp = _write_transcript(tmp_path, [use, res])
        payload = _stop_payload(tp)
        payload["session_id"] = "from-payload"
        _run_process(monkeypatch, sensor_db, payload)
        assert _session_ids(sensor_db) == ["from-payload"]


# --- Module load ----------------------------------------------------------------


class TestStdlibOnlyModuleLoad:
    """Loading the sensor must stay stdlib-only: no ``src/genesis`` on
    ``sys.path`` (that would expose ``mcp``/``memory`` as top-level modules)
    and no genesis import at load time -- scrub is imported lazily, inside
    a guard, only when a snippet is actually scrubbed. Run in a subprocess
    so the parent's already-imported genesis modules cannot mask a leak."""

    def test_module_load_neither_adds_src_genesis_nor_imports_scrub(self, tmp_path):
        code = (
            "import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('sensor_under_test', {str(SCRIPT)!r})\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "bad_path = [p for p in sys.path if p.rstrip('/').endswith('src/genesis')]\n"
            "print('bad_path', bad_path)\n"
            "print('scrub_loaded', 'genesis.transcript_analytics.scrub' in sys.modules)\n"
            "print('mcp_loaded', 'mcp' in sys.modules)\n"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            timeout=30,
            env={"PATH": "/usr/bin:/bin", "GENESIS_DB_PATH": str(tmp_path / "genesis.db")},
        )
        assert result.returncode == 0, result.stderr
        assert "bad_path []" in result.stdout
        assert "scrub_loaded False" in result.stdout
        assert "mcp_loaded False" in result.stdout


# --- Wiring -------------------------------------------------------------------


class TestScanEventsAreWired:
    """`_SCAN_EVENTS` and the settings.json registration must be the SAME SET.

    Accepting SessionEnd while `.claude/settings.json` registered only Stop made
    the advertised fallback unreachable in production (Codex P2, PR #1616) — the
    built-but-not-wired shape that #1597 itself was.

    Set EQUALITY, not one-way containment, because the mirror defect is just as
    silent: an event registered but NOT in `_SCAN_EVENTS` spawns a process on
    every occurrence that `_process` then drops on the floor. A one-directional
    version of this test was mutation-checked and let that through, along with an
    empty `_SCAN_EVENTS` passing vacuously — both are asserted against below.
    """

    def test_scan_events_and_settings_registration_are_the_same_set(self):
        settings = json.loads((REPO_ROOT / ".claude" / "settings.json").read_text())
        module = _load_module()
        accepted = set(module._SCAN_EVENTS)
        assert accepted, "_SCAN_EVENTS is empty — this test would pass vacuously"
        registered = {
            event
            for event, groups in settings["hooks"].items()
            for group in groups
            for hook in group.get("hooks", [])
            if "edit_failure_sensor.py" in hook.get("command", "")
        }
        assert registered == accepted, (
            f"_SCAN_EVENTS={sorted(accepted)} but .claude/settings.json registers "
            f"{sorted(registered)}. Accepted-but-unregistered events never reach the "
            f"sensor; registered-but-unaccepted events spawn a process that does nothing."
        )
def test_sensor_rows_leave_the_writer_only_columns_null(monkeypatch, tmp_path):
    """On the canonical schema, the sensor's rows carry no recorded_at and no
    error_class: MIN(recorded_at) marks the transcript writer's start, and a
    sensor value there would pull it back to the sensor's history (#4722)."""
    import asyncio

    import aiosqlite

    from genesis.db.schema import create_all_tables

    db_path = tmp_path / "canonical.db"

    async def _make():
        async with aiosqlite.connect(db_path) as db:
            await create_all_tables(db)
            await db.commit()

    asyncio.run(_make())
    tp = _write_transcript(
        tmp_path,
        [
            _tool_use("toolu_canon", file_path="/tmp/y.py"),
            _tool_result("toolu_canon", is_error=True),
        ],
    )
    _run_process(monkeypatch, db_path, _stop_payload(tp))
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT tool_use_id, recorded_at, error_class FROM tool_call_outcomes"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [("toolu_canon", None, None)]


def test_utc_overflow_timestamp_is_skipped_without_aborting_batch(
    monkeypatch, sensor_db, tmp_path
):
    """A stamp like 0001-01-01T00:00:00+01:00 raises OverflowError in astimezone(UTC).

    That record must be skipped without substituting the current time and without
    dropping subsequent valid records in the same transcript batch.
    """
    overflow_result = _tool_result("toolu_overflow", is_error=True)
    overflow_result["timestamp"] = "0001-01-01T00:00:00+01:00"
    valid_result = _tool_result("toolu_valid", is_error=True)
    valid_result["timestamp"] = _fresh_ts()
    tp = _write_transcript(
        tmp_path,
        [
            _tool_use("toolu_overflow", file_path="/tmp/a.py"),
            overflow_result,
            _tool_use("toolu_valid", file_path="/tmp/b.py"),
            valid_result,
        ],
    )
    _run_process(monkeypatch, sensor_db, _stop_payload(tp))
    conn = sqlite3.connect(sensor_db)
    try:
        rows = conn.execute(
            "SELECT tool_use_id FROM tool_call_outcomes ORDER BY tool_use_id"
        ).fetchall()
    finally:
        conn.close()
    assert rows == [("toolu_valid",)]
