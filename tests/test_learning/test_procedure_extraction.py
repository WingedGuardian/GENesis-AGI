"""Tests for the procedural extraction overhaul.

Covers:
- Stream 2: procedure_extraction.py (classify + post-processor)
- Stream 1: struggle_detector.py (action spine + scoring)
- Judge: judge.py (response parsing)
- Schema: scenario field threading
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from genesis.memory.extraction import Extraction
from genesis.memory.procedure_extraction import (
    classify_as_procedure,
)

# ── Stream 2: classify_as_procedure ──────────────────────────────────────────


class TestClassifyAsProcedure:
    """Tests for the procedure candidate classifier."""

    def _make_extraction(self, **overrides) -> Extraction:
        defaults = {
            "content": "When deploying to HA, you must fully uninstall the addon first because Docker caches layers",
            "extraction_type": "procedure_candidate",
            "confidence": 0.85,
            "entities": ["HA Supervisor", "Docker"],
            "scenario": "deploying updated code to a Home Assistant addon",
        }
        defaults.update(overrides)
        return Extraction(**defaults)

    def test_classifies_valid_procedure_candidate(self):
        ext = self._make_extraction()
        result = classify_as_procedure(ext)
        assert result is not None
        assert result["scenario"] == "deploying updated code to a Home Assistant addon"
        assert result["principle"] == ext.content
        assert "HA Supervisor" in result["tools_used"]

    def test_rejects_non_procedure_type(self):
        ext = self._make_extraction(extraction_type="entity")
        assert classify_as_procedure(ext) is None

    def test_rejects_missing_scenario(self):
        ext = self._make_extraction(scenario=None)
        assert classify_as_procedure(ext) is None

    def test_rejects_short_content(self):
        ext = self._make_extraction(content="Too short")
        assert classify_as_procedure(ext) is None

    def test_rejects_empty_scenario(self):
        ext = self._make_extraction(scenario="")
        # Extraction dataclass stores empty string; classify checks truthiness
        assert classify_as_procedure(ext) is None


# ── Stream 1: Struggle detection ────────────────────────────────────────────


class TestBuildActionSpine:
    """Tests for JSONL action spine parser."""

    def _write_jsonl(self, entries: list[dict]) -> Path:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            for entry in entries:
                f.write(json.dumps(entry) + "\n")
            return Path(f.name)

    def _tool_use_entry(self, name: str, args: dict, tool_id: str = "t1") -> dict:
        return {
            "type": "assistant",
            "message": {
                "content": [{
                    "type": "tool_use",
                    "name": name,
                    "input": args,
                    "id": tool_id,
                }],
            },
        }

    def _tool_result_entry(
        self, tool_id: str, content: str, is_error: bool | None = False
    ) -> dict:
        block = {
            "type": "tool_result",
            "tool_use_id": tool_id,
            "content": content,
        }
        if is_error is not None:  # None leaves the flag ABSENT, as CC often does
            block["is_error"] = is_error
        return {"type": "user", "message": {"content": [block]}}

    def _user_text_entry(self, text: str) -> dict:
        return {
            "type": "user",
            "message": {
                "content": [{
                    "type": "text",
                    "text": text,
                }],
            },
        }

    def test_parses_tool_use_and_result(self):
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([
            self._tool_use_entry("Bash", {"command": "ls"}, "t1"),
            self._tool_result_entry("t1", "/home/user"),
        ])
        spine = build_action_spine(path)
        assert len(spine) == 1
        assert spine[0]["tool"] == "Bash"
        assert spine[0]["outcome"] == "ok"

    def test_detects_error_result(self):
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([
            self._tool_use_entry("Bash", {"command": "cat /missing"}, "t1"),
            self._tool_result_entry("t1", "No such file", is_error=True),
        ])
        spine = build_action_spine(path)
        assert len(spine) == 1
        assert spine[0]["outcome"] == "error"
        assert "No such file" in spine[0]["error_text"]

    def test_absent_is_error_flag_with_json_error_body_is_a_failure(self):
        """#2849: CC omits is_error; an MCP tool returning a JSON error object
        as its whole result is a failure even unflagged."""
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([
            self._tool_use_entry("mcp__ledger__query", {}, "t1"),
            self._tool_result_entry("t1", '{"error":"No ledger found"}', is_error=None),
        ])
        spine = build_action_spine(path)
        assert spine[0]["outcome"] == "error"
        assert "No ledger found" in spine[0]["error_text"]
        assert spine[0]["failure_class"] == "mcp_error"

    def test_absent_is_error_flag_with_oversize_result_is_a_failure(self):
        from genesis.learning.procedural.struggle_detector import build_action_spine

        text = (
            "Error: result (135,207 characters) exceeds maximum allowed tokens. "
            "Output has been saved to /tmp/result.txt"
        )
        path = self._write_jsonl([
            self._tool_use_entry("Read", {"file_path": "/big.log"}, "t1"),
            self._tool_result_entry("t1", text, is_error=None),
        ])
        spine = build_action_spine(path)
        assert spine[0]["outcome"] == "error"
        assert spine[0]["failure_class"] == "oversize_result"

    def test_explicit_false_with_json_error_body_is_a_failure(self):
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([
            self._tool_use_entry("mcp__browser__click", {}, "t1"),
            self._tool_result_entry("t1", '{"error":"Click failed"}', is_error=False),
        ])
        spine = build_action_spine(path)
        assert spine[0]["outcome"] == "error"

    def test_json_null_error_is_not_a_failure(self):
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([
            self._tool_use_entry("mcp__x__list", {}, "t1"),
            self._tool_result_entry("t1", '{"error": null}', is_error=None),
            self._tool_use_entry("mcp__x__list", {}, "t2"),
            self._tool_result_entry("t2", '{"error": null}', is_error=False),
        ])
        spine = build_action_spine(path)
        assert all(e["outcome"] == "ok" for e in spine if e["type"] == "tool")

    def test_absent_flag_empty_json_error_stays_ok_and_adds_no_struggle(self):
        from genesis.learning.procedural.struggle_detector import (
            build_action_spine,
            score_struggle,
        )

        path = self._write_jsonl([
            self._tool_use_entry("mcp__genesis__provision_grow", {}, "t1"),
            self._tool_result_entry("t1", '{"ok": true, "error": ""}', is_error=None),
        ])
        spine = build_action_spine(path)
        assert spine[0]["outcome"] == "ok"
        assert spine[0]["failure_class"] is None
        assert score_struggle(spine) == 0.0

    def test_explicit_false_status_payload_with_error_field_stays_ok(self):
        from genesis.learning.procedural.struggle_detector import build_action_spine

        payload = json.dumps({
            "session_id": "child-1",
            "status": "failed",
            "output": "done",
            "error": "child exited with status 1",
        })
        path = self._write_jsonl([
            self._tool_use_entry("mcp__genesis_health__direct_session_status", {}, "t1"),
            self._tool_result_entry("t1", payload, is_error=False),
        ])
        spine = build_action_spine(path)
        assert spine[0]["outcome"] == "ok"
        assert spine[0]["failure_class"] is None

    def test_absent_flag_generic_error_prefix_is_not_a_failure(self):
        # A successful Read of a log file can start this way.
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([
            self._tool_use_entry("Read", {"file_path": "/app.log"}, "t1"),
            self._tool_result_entry("t1", "Error: connection refused\nTraceback ...", is_error=None),
        ])
        spine = build_action_spine(path)
        assert spine[0]["outcome"] == "ok"

    def test_absent_flag_success_stays_ok(self):
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([
            self._tool_use_entry("Edit", {"file_path": "/a.py"}, "t1"),
            self._tool_result_entry("t1", "The file has been updated.", is_error=None),
        ])
        spine = build_action_spine(path)
        assert spine[0]["outcome"] == "ok"

    def test_captures_user_messages(self):
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([
            self._user_text_entry("that didn't work, try again"),
        ])
        spine = build_action_spine(path)
        assert len(spine) == 1
        assert spine[0]["type"] == "user"

    def test_empty_file(self):
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([])
        spine = build_action_spine(path)
        assert spine == []

    def test_missing_file(self):
        from genesis.learning.procedural.struggle_detector import build_action_spine

        spine = build_action_spine(Path("/nonexistent/path.jsonl"))
        assert spine == []

    def test_build_spine_and_haystack_returns_both(self):
        """C2b: spine keeps user turns (for score_struggle); the grounding
        haystack carries the uncapped tool inputs and excludes user text."""
        from genesis.learning.procedural.struggle_detector import build_spine_and_haystack

        path = self._write_jsonl([
            self._tool_use_entry("Bash", {"command": "gh api repos/example-org/example-repo"}, "t1"),
            self._tool_result_entry("t1", "ok"),
            self._user_text_entry("try again"),
        ])
        spine, haystack = build_spine_and_haystack(path)
        assert any(e["type"] == "user" for e in spine)
        assert any(e["type"] == "tool" for e in spine)
        assert "gh api repos/example-org/example-repo" in haystack
        assert "try again" not in haystack  # user text never grounds a procedure

    def test_haystack_excludes_exitplanmode(self):
        from genesis.learning.procedural.struggle_detector import build_spine_and_haystack

        path = self._write_jsonl([
            self._tool_use_entry("ExitPlanMode", {"plan": "SECRET_PLAN_TEXT"}, "t1"),
            self._tool_use_entry("Bash", {"command": "echo hi"}, "t2"),
            self._tool_result_entry("t2", "hi"),
        ])
        _spine, haystack = build_spine_and_haystack(path)
        assert "SECRET_PLAN_TEXT" not in haystack  # plan prose, not an action
        assert "echo hi" in haystack

    def test_haystack_is_uncapped_vs_capped_spine(self):
        """The grounding haystack keeps the FULL command even when the spine's
        args_summary is per-tool capped (Bash → 800)."""
        from genesis.learning.procedural.struggle_detector import build_spine_and_haystack

        long_cmd = "echo " + "A" * 1500 + "_TAIL_MARKER"
        path = self._write_jsonl([
            self._tool_use_entry("Bash", {"command": long_cmd}, "t1"),
            self._tool_result_entry("t1", "ok"),
        ])
        spine, haystack = build_spine_and_haystack(path)
        assert "_TAIL_MARKER" not in spine[0]["args_summary"]  # spine capped
        assert "_TAIL_MARKER" in haystack  # haystack uncapped

    def test_build_action_spine_wrapper_matches_first_half(self):
        from genesis.learning.procedural.struggle_detector import (
            build_action_spine,
            build_spine_and_haystack,
        )
        path = self._write_jsonl([
            self._tool_use_entry("Bash", {"command": "ls"}, "t1"),
            self._tool_result_entry("t1", "ok"),
        ])
        assert build_action_spine(path) == build_spine_and_haystack(path)[0]


class TestScoreStruggle:
    """Tests for struggle scoring heuristics."""

    def _make_spine(self, tools: list[tuple[str, str, str]]) -> list[dict]:
        """Create spine from (tool, args, outcome) tuples."""
        spine = []
        for i, (tool, args, outcome) in enumerate(tools, 1):
            spine.append({
                "turn": i,
                "type": "tool",
                "tool": tool,
                "args_summary": args,
                "outcome": outcome,
                "error_text": "error" if outcome == "error" else "",
            })
        return spine

    def test_no_struggle_clean_session(self):
        from genesis.learning.procedural.struggle_detector import score_struggle

        spine = self._make_spine([
            ("Bash", "ls", "ok"),
            ("Read", "/path", "ok"),
            ("Edit", "file.py", "ok"),
        ])
        assert score_struggle(spine) < 0.3

    def test_high_error_rate_scores_high(self):
        from genesis.learning.procedural.struggle_detector import score_struggle

        spine = self._make_spine([
            ("Bash", "cmd1", "error"),
            ("Bash", "cmd2", "error"),
            ("Bash", "cmd3", "error"),
            ("Read", "file", "ok"),
        ])
        # 3/4 = 75% error rate → should score high
        assert score_struggle(spine) >= 0.3

    def test_retries_score_high(self):
        from genesis.learning.procedural.struggle_detector import score_struggle

        spine = self._make_spine([
            ("Bash", "scp -r dir/ dest/", "ok"),
            ("Bash", "scp -r dir/* dest/", "ok"),
            ("Bash", "scp dir/ dest/", "ok"),
            ("Bash", "rsync dir/ dest/", "ok"),
        ])
        # 3 retries of same tool with different args
        assert score_struggle(spine) >= 0.2

    def test_empty_spine_scores_zero(self):
        from genesis.learning.procedural.struggle_detector import score_struggle

        assert score_struggle([]) == 0.0

    def test_few_tool_calls_scores_zero(self):
        from genesis.learning.procedural.struggle_detector import score_struggle

        spine = self._make_spine([("Bash", "ls", "ok")])
        assert score_struggle(spine) == 0.0


class TestFormatSpineForJudge:
    """Tests for Judge-ready spine formatting."""

    def test_formats_tool_entry(self):
        from genesis.learning.procedural.struggle_detector import format_spine_for_judge

        spine = [{
            "turn": 1, "type": "tool", "tool": "Bash",
            "args_summary": '{"command": "ls"}', "outcome": "ok", "error_text": "",
        }]
        text = format_spine_for_judge(spine)
        assert "[T=1] TOOL: Bash" in text
        assert "-> OK" in text

    def test_formats_error_entry(self):
        from genesis.learning.procedural.struggle_detector import format_spine_for_judge

        spine = [{
            "turn": 2, "type": "tool", "tool": "Read",
            "args_summary": "/missing.py", "outcome": "error",
            "error_text": "File not found",
        }]
        text = format_spine_for_judge(spine)
        assert "-> ERR: File not found" in text

    def test_drops_user_entry(self):
        """C2b user-blind view: user turns are dropped (a procedure is about what
        Genesis DID, never what the user said)."""
        from genesis.learning.procedural.struggle_detector import format_spine_for_judge

        spine = [{
            "turn": 3, "type": "user", "tool": None,
            "args_summary": "try again", "outcome": "ok", "error_text": "",
        }]
        text = format_spine_for_judge(spine)
        assert text == ""  # only user turns → empty
        assert "USER" not in text

    def test_keeps_tool_drops_interleaved_user(self):
        """Tool entries are kept; an interleaved user turn is omitted."""
        from genesis.learning.procedural.struggle_detector import format_spine_for_judge

        spine = [
            {"turn": 1, "type": "tool", "tool": "Bash",
             "args_summary": '{"command": "ls"}', "outcome": "ok", "error_text": ""},
            {"turn": 2, "type": "user", "tool": None,
             "args_summary": "try again", "outcome": "ok", "error_text": ""},
        ]
        text = format_spine_for_judge(spine)
        assert "[T=1] TOOL: Bash" in text
        assert "USER" not in text and "try again" not in text


# ── Judge response parsing ──────────────────────────────────────────────────


class TestJudgeResponseParsing:
    """Tests for Judge LLM response parsing."""

    def test_parses_valid_json_in_backticks(self):
        from genesis.learning.procedural.judge import _parse_judge_response

        response = '''```json
{
  "worth_storing": true,
  "reason": "valid procedure",
  "task_type": "ha-addon-deploy",
  "principle": "Always uninstall HA addon before rebuild",
  "steps": ["1. Uninstall", "2. Rebuild"],
  "tools_used": ["Bash"],
  "context_tags": ["ha", "docker"]
}
```'''
        data = _parse_judge_response(response)
        assert data is not None
        assert data["task_type"] == "ha-addon-deploy"

    def test_rejects_worth_storing_false(self):
        from genesis.learning.procedural.judge import _parse_judge_response

        response = '```json\n{"worth_storing": false, "reason": "too specific"}\n```'
        assert _parse_judge_response(response) is None

    def test_rejects_missing_required_fields(self):
        from genesis.learning.procedural.judge import _parse_judge_response

        response = '```json\n{"worth_storing": true, "task_type": "test"}\n```'
        assert _parse_judge_response(response) is None  # missing principle, steps

    def test_rejects_malformed_json(self):
        from genesis.learning.procedural.judge import _parse_judge_response

        assert _parse_judge_response("not json at all") is None

    def test_parses_raw_json_without_backticks(self):
        from genesis.learning.procedural.judge import _parse_judge_response

        response = '{"worth_storing": true, "task_type": "test", "principle": "do X", "steps": ["1"]}'
        data = _parse_judge_response(response)
        assert data is not None


# ── Schema: scenario threading ──────────────────────────────────────────────


class TestScenarioField:
    """Tests for scenario field in Extraction dataclass."""

    def test_extraction_has_scenario_field(self):
        ext = Extraction(
            content="test",
            extraction_type="procedure_candidate",
            confidence=0.9,
            scenario="when deploying to HA",
        )
        assert ext.scenario == "when deploying to HA"

    def test_scenario_defaults_to_none(self):
        ext = Extraction(
            content="test",
            extraction_type="entity",
            confidence=0.9,
        )
        assert ext.scenario is None

    def test_parse_captures_scenario(self):
        from genesis.memory.extraction import parse_extraction_response_full

        response = '''```json
{
  "extractions": [{
    "content": "Always uninstall HA addon before rebuild",
    "type": "procedure_candidate",
    "confidence": 0.85,
    "entities": ["HA Supervisor"],
    "scenario": "deploying updated code to HA addon",
    "relationships": []
  }],
  "session_keywords": ["ha"],
  "session_topic": "HA deployment"
}
```'''
        result = parse_extraction_response_full(response)
        assert len(result.extractions) == 1
        ext = result.extractions[0]
        assert ext.extraction_type == "procedure_candidate"
        assert ext.scenario == "deploying updated code to HA addon"

    def test_parse_procedure_candidate_type_not_defaulted(self):
        """Verify procedure_candidate is in the valid type list."""
        from genesis.memory.extraction import parse_extraction_response_full

        response = '''```json
{
  "extractions": [{
    "content": "test content for procedure",
    "type": "procedure_candidate",
    "confidence": 0.8,
    "entities": [],
    "relationships": []
  }],
  "session_keywords": [],
  "session_topic": ""
}
```'''
        result = parse_extraction_response_full(response)
        assert result.extractions[0].extraction_type == "procedure_candidate"


# ── Additional tests from specialist review ─────────────────────────────────


class TestBuildActionSpineEdgeCases:
    """Edge cases for action spine parser (T5, T6 from testing specialist)."""

    def _write_jsonl(self, entries: list[dict]) -> Path:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            for entry in entries:
                f.write(json.dumps(entry) + "\n")
            return Path(f.name)

    def test_orphaned_tool_use_marked_as_error(self):
        """T5: tool_use with no matching tool_result → outcome='error'."""
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([{
            "type": "assistant",
            "message": {"content": [{
                "type": "tool_use",
                "name": "Bash",
                "input": {"command": "long-running-cmd"},
                "id": "orphan_1",
            }]},
        }])
        spine = build_action_spine(path)
        assert len(spine) == 1
        assert spine[0]["outcome"] == "error"
        assert "no result received" in spine[0]["error_text"]

    def test_string_content_block(self):
        """T6: message.content as plain string (not list)."""
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([{
            "type": "user",
            "message": {"content": "hello, this is plain text"},
        }])
        spine = build_action_spine(path)
        assert len(spine) == 1
        assert spine[0]["type"] == "user"
        assert "hello, this is plain text" in spine[0]["args_summary"]

    def test_malformed_jsonl_lines_skipped(self):
        """Garbage lines interspersed with valid entries."""
        from genesis.learning.procedural.struggle_detector import build_action_spine

        with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
            f.write("not valid json\n")
            f.write('{"partial": \n')
            f.write(json.dumps({
                "type": "user",
                "message": {"content": [{"type": "text", "text": "valid entry"}]},
            }) + "\n")
            f.write("more garbage\n")
            path = Path(f.name)

        spine = build_action_spine(path)
        assert len(spine) == 1
        assert spine[0]["args_summary"] == "valid entry"

    def test_multiple_tool_uses_in_one_message(self):
        """Assistant message with multiple tool_use blocks."""
        from genesis.learning.procedural.struggle_detector import build_action_spine

        path = self._write_jsonl([
            {
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}, "id": "t1"},
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "/a"}, "id": "t2"},
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "file.txt", "is_error": False},
                    {"type": "tool_result", "tool_use_id": "t2", "content": "contents", "is_error": False},
                ]},
            },
        ])
        spine = build_action_spine(path)
        tool_entries = [e for e in spine if e["type"] == "tool"]
        assert len(tool_entries) == 2
        assert tool_entries[0]["tool"] == "Bash"
        assert tool_entries[1]["tool"] == "Read"
        assert all(e["outcome"] == "ok" for e in tool_entries)

    def test_bash_success_with_error_shaped_json_stdout_stays_ok(self):
        """A zero-exit Bash call printing error-shaped JSON data must stay ok
        (score 0.0), not be reclassified as mcp_error."""
        from genesis.learning.procedural.struggle_detector import (
            build_action_spine,
            score_struggle,
        )

        path = self._write_jsonl([
            {
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "cat fixture.json"}, "id": "b1"},
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "b1",
                        "content": '{"error":"example failure fixture"}',
                        "is_error": False,
                    },
                ]},
            },
            {
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "/a.py"}, "id": "r1"},
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "r1", "content": "ok", "is_error": False},
                ]},
            },
        ])
        spine = build_action_spine(path)
        tool_entries = [e for e in spine if e["type"] == "tool"]
        assert len(tool_entries) == 2
        assert tool_entries[0]["outcome"] == "ok"
        assert tool_entries[0]["failure_class"] is None
        assert score_struggle(spine) == 0.0

    def test_unflagged_child_status_lookup_with_error_data_leaves_struggle_score_unchanged(self):
        """A successful MCP direct_session_status call with omitted is_error
        returning a child's error field as data must leave the struggle score
        unchanged (>=3 tool calls so score_struggle is active), while a real
        MCP failure envelope still counts and raises the score."""
        from genesis.learning.procedural.struggle_detector import (
            build_action_spine,
            score_struggle,
        )

        child_status_payload = json.dumps({
            "session_id": "child-1",
            "status": "failed",
            "tools_summary": {"Bash": 2},
            "stream_lines_dropped": 0,
            "error": "child process exited 1",
            "duration_s": 12.4,
            "caller_context": None,
        })
        path = self._write_jsonl([
            {
                "type": "assistant",
                "message": {"content": [
                    {
                        "type": "tool_use",
                        "name": "mcp__genesis__direct_session_status",
                        "input": {"session_id": "child-1"},
                        "id": "ds1",
                    },
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "ds1",
                        "content": child_status_payload,
                    },
                ]},
            },
            {
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "/a.py"}, "id": "r1"},
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "r1", "content": "ok"},
                ]},
            },
            {
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "echo ok"}, "id": "b1"},
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "b1", "content": "ok"},
                ]},
            },
        ])
        spine = build_action_spine(path)
        tool_entries = [e for e in spine if e["type"] == "tool"]
        assert len(tool_entries) == 3
        assert tool_entries[0]["outcome"] == "ok"
        assert tool_entries[0]["failure_class"] is None
        assert score_struggle(spine) == 0.0

        mcp_fail_path = self._write_jsonl([
            {
                "type": "assistant",
                "message": {"content": [
                    {
                        "type": "tool_use",
                        "name": "mcp__genesis__web_fetch",
                        "input": {"url": "https://example.invalid"},
                        "id": "m1",
                    },
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "m1",
                        "content": '{"error":"Invalid domain"}',
                    },
                ]},
            },
            {
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "/a.py"}, "id": "r2"},
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "r2", "content": "ok"},
                ]},
            },
            {
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "echo ok"}, "id": "b2"},
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "b2", "content": "ok"},
                ]},
            },
        ])
        fail_spine = build_action_spine(mcp_fail_path)
        fail_entries = [e for e in fail_spine if e["type"] == "tool"]
        assert len(fail_entries) == 3
        assert fail_entries[0]["outcome"] == "error"
        assert fail_entries[0]["failure_class"] == "mcp_error"
        assert score_struggle(fail_spine) > 0.0

    def test_unflagged_file_read_with_json_error_field_leaves_struggle_score_unchanged(self):
        """A successful Read returning JSON with a top-level error field and
        omitted is_error must stay ok and leave the struggle score unchanged."""
        from genesis.learning.procedural.struggle_detector import (
            build_action_spine,
            score_struggle,
        )

        path = self._write_jsonl([
            {
                "type": "assistant",
                "message": {"content": [
                    {
                        "type": "tool_use",
                        "name": "Read",
                        "input": {"file_path": "/fixtures/sample_error.json"},
                        "id": "r_err",
                    },
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "r_err",
                        "content": '{"error":"example failure fixture"}',
                    },
                ]},
            },
            {
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "Bash", "input": {"command": "echo ok"}, "id": "b1"},
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "b1", "content": "ok"},
                ]},
            },
            {
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "name": "Grep", "input": {"pattern": "ok"}, "id": "g1"},
                ]},
            },
            {
                "type": "user",
                "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "g1", "content": "match"},
                ]},
            },
        ])
        spine = build_action_spine(path)
        tool_entries = [e for e in spine if e["type"] == "tool"]
        assert len(tool_entries) == 3
        assert tool_entries[0]["outcome"] == "ok"
        assert tool_entries[0]["failure_class"] is None
        assert score_struggle(spine) == 0.0


class TestJudgeResponseParsingEdgeCases:
    """Additional Judge parsing tests (from testing specialist)."""

    def test_rejects_json_array(self):
        """LLM returns [{...}] instead of {...}."""
        from genesis.learning.procedural.judge import _parse_judge_response

        response = '[{"worth_storing": true, "task_type": "t", "principle": "p", "steps": ["1"]}]'
        assert _parse_judge_response(response) is None

    def test_rejects_empty_string(self):
        from genesis.learning.procedural.judge import _parse_judge_response

        assert _parse_judge_response("") is None

    def test_rejects_html_garbage(self):
        from genesis.learning.procedural.judge import _parse_judge_response

        assert _parse_judge_response("<html><body>Error 500</body></html>") is None

    def test_rejects_empty_task_type(self):
        from genesis.learning.procedural.judge import _parse_judge_response

        response = '{"worth_storing": true, "task_type": "", "principle": "p", "steps": ["1"]}'
        assert _parse_judge_response(response) is None

    def test_rejects_empty_steps(self):
        from genesis.learning.procedural.judge import _parse_judge_response

        response = '{"worth_storing": true, "task_type": "t", "principle": "p", "steps": []}'
        assert _parse_judge_response(response) is None


class TestScoreStruggleSignals:
    """Individual signal tests (from testing specialist)."""

    def test_user_corrections_increase_score(self):
        """User correction phrases should increase struggle score."""
        from genesis.learning.procedural.struggle_detector import score_struggle

        # Base: 4 clean tool calls
        base_spine = [
            {"turn": i, "type": "tool", "tool": "Bash",
             "args_summary": f"cmd{i}", "outcome": "ok", "error_text": ""}
            for i in range(1, 5)
        ]
        base_score = score_struggle(base_spine)

        # Add user correction
        with_correction = base_spine + [{
            "turn": 5, "type": "user", "tool": None,
            "args_summary": "that didn't work, try again",
            "outcome": "ok", "error_text": "",
        }]
        corrected_score = score_struggle(with_correction)
        assert corrected_score > base_score

    def test_approach_pivots_detected(self):
        """Tool changes after error clusters should increase score."""
        from genesis.learning.procedural.struggle_detector import score_struggle

        spine = [
            {"turn": 1, "type": "tool", "tool": "Bash",
             "args_summary": "scp file", "outcome": "error", "error_text": "err"},
            {"turn": 2, "type": "tool", "tool": "Bash",
             "args_summary": "scp file2", "outcome": "error", "error_text": "err"},
            {"turn": 3, "type": "tool", "tool": "Read",
             "args_summary": "docs", "outcome": "ok", "error_text": ""},
            {"turn": 4, "type": "tool", "tool": "Read",
             "args_summary": "more", "outcome": "error", "error_text": "err"},
            {"turn": 5, "type": "tool", "tool": "Edit",
             "args_summary": "fix", "outcome": "ok", "error_text": ""},
        ]
        score = score_struggle(spine)
        # Has errors + pivots, should be non-trivial
        assert score > 0.2


# ── Stream 2: per-session extraction throttle (max_new) ──────────────────────


def _proc_candidate_extraction() -> Extraction:
    return Extraction(
        content="When deploying to HA, you must fully uninstall the addon "
                "first because Docker caches layers",
        extraction_type="procedure_candidate",
        confidence=0.85,
        entities=["HA Supervisor", "Docker"],
        scenario="deploying updated code to a Home Assistant addon",
    )


def test_extract_procedures_from_chunk_returns_candidates():
    """Flag-only (C2b): the chunk path CLASSIFIES candidates and returns them as
    a list — no Judge call, no storage. Their existence is a session-level signal
    that triggers the whole-session builder."""
    from genesis.memory import procedure_extraction as pe

    exts = [_proc_candidate_extraction() for _ in range(5)]
    candidates = pe.extract_procedures_from_chunk(exts)
    assert isinstance(candidates, list)
    assert len(candidates) == 5
    assert all("scenario" in c and "principle" in c for c in candidates)


def test_extract_procedures_from_chunk_filters_non_candidates():
    """Non-procedure extractions are filtered out of the candidate list."""
    from genesis.memory import procedure_extraction as pe

    exts = [
        _proc_candidate_extraction(),
        Extraction(content="x" * 60, extraction_type="entity", confidence=0.9, scenario="s"),
    ]
    candidates = pe.extract_procedures_from_chunk(exts)
    assert len(candidates) == 1


class TestSummarizeArgs:
    """Per-tool-type arg caps for the action spine (C2a builder fix). Replaces
    the old flat 80-char truncation that destroyed real commands."""

    def test_bash_keeps_full_command(self):
        from genesis.learning.procedural.struggle_detector import _summarize_args
        cmd = ("openssl s_client -connect api.openai.com:443 -showcerts 2>/dev/null "
               "| grep -A3 'subject\\|issuer'")
        out = _summarize_args("Bash", {"command": cmd})
        # Old 80-char cap would have cut at "...openai.com:443 -showc"; now intact.
        assert "grep -A3" in out

    def test_exitplanmode_dropped(self):
        from genesis.learning.procedural.struggle_detector import _summarize_args
        assert _summarize_args("ExitPlanMode", {"plan": "x" * 500}) == ""

    def test_edit_symmetric_keeps_old_and_new(self):
        from genesis.learning.procedural.struggle_detector import _summarize_args
        out = _summarize_args(
            "Edit", {"file_path": "/x.py", "old_string": "A" * 1000, "new_string": "B" * 1000},
        )
        d = json.loads(out)
        assert d["file_path"] == "/x.py"
        assert len(d["old"]) == 400 and len(d["new"]) == 400  # both ends preserved

    def test_mcp_tool_moderate_cap(self):
        from genesis.learning.procedural.struggle_detector import _summarize_args
        out = _summarize_args("mcp__genesis_health__foo", {"q": "z" * 1000})
        assert len(out) == 400

    def test_unknown_tool_default_cap(self):
        from genesis.learning.procedural.struggle_detector import _summarize_args
        out = _summarize_args("SomeNewTool", {"q": "z" * 1000})
        assert len(out) == 300


def test_format_spine_caps_pathological_size():
    """A huge spine is truncated to fit the judge context, keeping the END."""
    from genesis.learning.procedural.struggle_detector import (
        _MAX_SPINE_CHARS,
        format_spine_for_judge,
    )
    spine = [{"turn": i, "type": "tool", "tool": "Bash",
              "args_summary": "x" * 500, "outcome": "ok", "error_text": ""}
             for i in range(2000)]
    spine.append({"turn": 9999, "type": "tool", "tool": "Bash",
                  "args_summary": "THE_FINAL_FIX_COMMAND", "outcome": "ok", "error_text": ""})
    out = format_spine_for_judge(spine)
    assert len(out) <= _MAX_SPINE_CHARS + 64
    assert "earlier turns truncated" in out
    assert "THE_FINAL_FIX_COMMAND" in out  # resolution (end) preserved


def test_judge_spine_scrubs_credentials_from_flagged_and_unflagged_errors(tmp_path):
    """Tool errors that echo credential-shaped values must never leak raw secrets
    into error_text or format_spine_for_judge, on either flagged or unflagged paths."""
    from genesis.learning.procedural.struggle_detector import (
        build_spine_and_haystack,
        format_spine_for_judge,
    )

    secret = "sk-ant-" + "api03-" + ("A1b2C3d4E5" * 4)
    error_body = json.dumps({"error": f"auth failed for {secret}"})

    for idx, is_error_flag in enumerate((True, None)):
        result_block: dict = {
            "type": "tool_result",
            "tool_use_id": f"tu-cred-{idx}",
            "content": error_body,
        }
        if is_error_flag is not None:
            result_block["is_error"] = is_error_flag

        transcript = tmp_path / f"cred_leak_{idx}.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "id": f"tu-cred-{idx}",
                                        "name": "mcp__ledger__query",
                                        "input": {"query": "status"},
                                    }
                                ]
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "user",
                            "message": {"content": [result_block]},
                        }
                    ),
                ]
            )
            + "\n"
        )

        spine, _haystack = build_spine_and_haystack(transcript)
        tool_entries = [e for e in spine if e["type"] == "tool"]
        assert len(tool_entries) == 1
        assert tool_entries[0]["outcome"] == "error"
        assert secret not in tool_entries[0]["error_text"]
        judge_prompt = format_spine_for_judge(spine)
        assert secret not in judge_prompt
        assert "ERR:" in judge_prompt


def test_scrub_error_text_withholds_oversized_or_unscrubbable_text(monkeypatch):
    from genesis.learning import corrections
    from genesis.learning.procedural.struggle_detector import (
        _FAILURE_TEXT_CAP,
        _scrub_error_text,
    )

    assert _scrub_error_text("x" * (_FAILURE_TEXT_CAP + 1)) == "[redacted:withheld]"

    def boom(_text: str) -> str:
        raise RuntimeError("scrubber unavailable")

    monkeypatch.setattr(corrections, "_redacted", boom)
    assert _scrub_error_text("Exit code 1: secret") == "[redacted:withheld]"


def test_judge_spine_scrubs_nested_escaped_json_credentials_and_withholds_on_scrub_failure(
    tmp_path, monkeypatch
):
    """Unflagged MCP errors echoing escaped inner JSON credentials must have
    the nested password redacted before reaching error_text or the judge prompt,
    and a scrub_text failure must fail closed to [redacted:withheld]."""
    from genesis.learning.procedural.struggle_detector import (
        _scrub_error_text,
        build_spine_and_haystack,
        format_spine_for_judge,
    )
    from genesis.transcript_analytics import scrub

    nested_pw = "nested-secret-pw-9f8e7d"
    error_body = json.dumps({"error": f'auth failed: {{"password":"{nested_pw}"}}'})
    transcript = tmp_path / "nested_cred.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "tu-nested-1",
                                    "name": "mcp__ledger__query",
                                    "input": {"query": "status"},
                                }
                            ]
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "tu-nested-1",
                                    "content": error_body,
                                }
                            ]
                        },
                    }
                ),
            ]
        )
        + "\n"
    )

    spine, _haystack = build_spine_and_haystack(transcript)
    tool_entries = [e for e in spine if e["type"] == "tool"]
    assert len(tool_entries) == 1
    assert tool_entries[0]["outcome"] == "error"
    assert nested_pw not in tool_entries[0]["error_text"]
    judge_prompt = format_spine_for_judge(spine)
    assert nested_pw not in judge_prompt
    assert "ERR:" in judge_prompt

    monkeypatch.setattr(scrub, "scrub_text", lambda _text: (None, True))
    assert _scrub_error_text('{"error":"opaque"}') == "[redacted:withheld]"
