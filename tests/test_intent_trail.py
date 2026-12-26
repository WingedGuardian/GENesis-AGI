"""Tests for session intent trail — pivot detection and formatting."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

from tests.conftest import private_module

# The hook script lives in scripts/, not a package — load it manually
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
_HOOK_PATH = _SCRIPTS_DIR / "proactive_memory_hook.py"

# Load the module from file path, without leaving the name registered for the
# rest of the session — see tests.conftest. No production code imports this one
# by bare name at call time, so it is not the exploitable shape `review_state`
# was; converted anyway so the helper is the one way this repo loads a script
# privately. NOT because the tree is clean: ~22 test modules still register a
# shared name without restoring it. Every one is a FIRST bind — no other module
# binds those names, which is why the census finds zero replacements — but that
# is a property of today's tree, not an invariant. The two locked names are the
# two production imports at call time.
_mod = private_module("proactive_memory_hook", _HOOK_PATH)

_jaccard_similarity = _mod._jaccard_similarity
_detect_pivot = _mod._detect_pivot
_update_and_format_trail = _mod._update_and_format_trail
_load_trail = _mod._load_trail
_save_trail = _mod._save_trail
_extract_keywords = _mod._extract_keywords
_PIVOT_SIMILARITY_THRESHOLD = _mod._PIVOT_SIMILARITY_THRESHOLD
_PIVOT_DEBOUNCE_MSGS = _mod._PIVOT_DEBOUNCE_MSGS


class TestJaccardSimilarity:
    def test_identical(self) -> None:
        assert _jaccard_similarity(["a", "b", "c"], ["a", "b", "c"]) == 1.0

    def test_disjoint(self) -> None:
        assert _jaccard_similarity(["a", "b"], ["c", "d"]) == 0.0

    def test_partial_overlap(self) -> None:
        sim = _jaccard_similarity(["a", "b", "c"], ["a", "d", "e"])
        assert 0.1 < sim < 0.3  # 1/5 = 0.2

    def test_empty_first(self) -> None:
        assert _jaccard_similarity([], ["a", "b"]) == 0.0

    def test_empty_second(self) -> None:
        assert _jaccard_similarity(["a", "b"], []) == 0.0

    def test_both_empty(self) -> None:
        assert _jaccard_similarity([], []) == 0.0


class TestDetectPivot:
    def test_first_message_is_always_pivot(self) -> None:
        trail = {"pivots": [], "last_keywords": [], "msg_count": 0}
        assert _detect_pivot(["executor", "pipeline"], trail) is True

    def test_similar_keywords_no_pivot(self) -> None:
        trail = {
            "pivots": [{"idx": 0, "at_msg": 1}],
            "last_keywords": ["executor", "pipeline", "test"],
            "msg_count": 10,
        }
        assert _detect_pivot(["executor", "pipeline", "run"], trail) is False

    def test_different_keywords_triggers_pivot(self) -> None:
        trail = {
            "pivots": [{"idx": 0, "at_msg": 1}],
            "last_keywords": ["executor", "pipeline", "test"],
            "msg_count": 10,
        }
        assert _detect_pivot(["memory", "recall", "search"], trail) is True

    def test_debounce_prevents_rapid_pivots(self) -> None:
        trail = {
            "pivots": [{"idx": 0, "at_msg": 8}],
            "last_keywords": ["executor", "pipeline"],
            "msg_count": 9,  # Only 1 message since last pivot
        }
        assert _detect_pivot(["memory", "recall", "search"], trail) is False

    def test_debounce_allows_after_threshold(self) -> None:
        trail = {
            "pivots": [{"idx": 0, "at_msg": 5}],
            "last_keywords": ["executor", "pipeline"],
            "msg_count": 9,  # 4 messages since last pivot (> debounce of 3)
        }
        assert _detect_pivot(["memory", "recall", "search"], trail) is True

    def test_empty_keywords_no_pivot(self) -> None:
        trail = {"pivots": [], "last_keywords": ["something"], "msg_count": 5}
        assert _detect_pivot([], trail) is False


class TestTrailIO:
    def test_load_missing_file(self, tmp_path: Path) -> None:
        with patch.object(_mod, "_TRAIL_DIR", tmp_path):
            trail = _load_trail("nonexistent-session")
            assert trail["pivots"] == []
            assert trail["msg_count"] == 0

    def test_save_and_load_roundtrip(self, tmp_path: Path) -> None:
        with patch.object(_mod, "_TRAIL_DIR", tmp_path):
            trail = {
                "session_id": "test-123",
                "pivots": [{"idx": 0, "label": "test topic", "ts": "2026-01-01"}],
                "last_keywords": ["test", "topic"],
                "msg_count": 5,
            }
            _save_trail("test-123", trail)
            loaded = _load_trail("test-123")
            assert loaded["pivots"] == trail["pivots"]
            assert loaded["msg_count"] == 5


class TestUpdateAndFormatTrail:
    def test_returns_none_under_2_pivots(self, tmp_path: Path) -> None:
        with patch.object(_mod, "_TRAIL_DIR", tmp_path), \
             patch.object(_mod, "_DB_PATH", tmp_path / "fake.db"):
            result = _update_and_format_trail("s1", ["executor", "pipeline"], "test prompt")
            # First call creates pivot 0 — but only 1 pivot, so None
            assert result is None

    def test_returns_trail_with_2_pivots(self, tmp_path: Path) -> None:
        with patch.object(_mod, "_TRAIL_DIR", tmp_path), \
             patch.object(_mod, "_DB_PATH", tmp_path / "fake.db"):
            # First pivot
            _update_and_format_trail("s1", ["executor", "pipeline"], "fix the executor")
            # Simulate enough messages for debounce
            trail = _load_trail("s1")
            trail["msg_count"] = 10
            _save_trail("s1", trail)
            # Second pivot with different keywords
            result = _update_and_format_trail("s1", ["memory", "recall", "search"], "search memory")
            assert result is not None
            assert "[Session trail]" in result
            assert "→" in result

    def test_no_session_id_returns_none(self) -> None:
        result = _update_and_format_trail("", ["test"], "test")
        assert result is None

    def test_trail_format_arrow_separated(self, tmp_path: Path) -> None:
        with patch.object(_mod, "_TRAIL_DIR", tmp_path), \
             patch.object(_mod, "_DB_PATH", tmp_path / "fake.db"):
            # Manually build a trail with 3 pivots
            trail = {
                "session_id": "s2",
                "pivots": [
                    {"idx": 0, "label": "topic one", "ts": "", "at_msg": 1},
                    {"idx": 1, "label": "topic two", "ts": "", "at_msg": 5},
                    {"idx": 2, "label": "topic three", "ts": "", "at_msg": 10},
                ],
                "last_keywords": ["topic", "three"],
                "msg_count": 15,
            }
            _save_trail("s2", trail)
            # Call with same keywords — no new pivot, just format
            result = _update_and_format_trail("s2", ["topic", "three"], "topic three stuff")
            assert result == "[Session trail] topic one → topic two → topic three"

    def test_full_arc_shown_under_cap(self, tmp_path: Path) -> None:
        """A long-but-under-cap session shows its FULL arc (no truncation) — early topics
        must survive, not just the recent tail. Regression: the old 8-window dropped an
        early audit phase before a later backup phase, so only the tail was visible."""
        with patch.object(_mod, "_TRAIL_DIR", tmp_path), \
             patch.object(_mod, "_DB_PATH", tmp_path / "fake.db"):
            pivots = [
                {"idx": i, "label": f"topic {i}", "ts": "", "at_msg": i * 5}
                for i in range(30)  # 30 < 50 cap → full arc
            ]
            _save_trail("s3", {"session_id": "s3", "pivots": pivots,
                               "last_keywords": ["topic", "twentynine"], "msg_count": 150})
            result = _update_and_format_trail("s3", ["topic", "twentynine"], "topic twentynine")
            assert result is not None
            assert not result.startswith("[Session trail] … → "), "under cap → no truncation"
            assert "topic 0 " in result and "topic 29" in result, "full arc must show first+last"

    def test_long_trail_truncated_at_cap(self, tmp_path: Path) -> None:
        """Beyond the cap, show the most recent _MAX_TRAIL_DISPLAY pivots + a '… →' prefix."""
        with patch.object(_mod, "_TRAIL_DIR", tmp_path), \
             patch.object(_mod, "_DB_PATH", tmp_path / "fake.db"):
            n = _mod._MAX_TRAIL_DISPLAY + 5
            pivots = [
                {"idx": i, "label": f"topic {i}", "ts": "", "at_msg": i * 5}
                for i in range(n)
            ]
            _save_trail("s4", {"session_id": "s4", "pivots": pivots,
                               "last_keywords": ["topic", "last"], "msg_count": n * 5})
            result = _update_and_format_trail("s4", ["topic", "last"], "topic last")
            assert result is not None
            assert result.startswith("[Session trail] … → ")
            assert f"topic {n - 1}" in result                 # most recent shown
            assert "topic 0 " not in result                   # earliest dropped beyond cap


class TestObservationStorage:
    @staticmethod
    def _make_db(tmp_path: Path) -> Path:
        db_path = tmp_path / "test.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """CREATE TABLE observations (
                id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                type TEXT NOT NULL,
                content TEXT NOT NULL,
                priority TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT,
                origin_class TEXT
            )"""
        )
        conn.commit()
        conn.close()
        return db_path

    def test_pivot_observation_written(self, tmp_path: Path) -> None:
        db_path = self._make_db(tmp_path)

        _mod._record_pivot_observation(db_path, "test-session", "memory search", "let's search memory")

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT source, type, content, expires_at, origin_class FROM observations"
        ).fetchone()
        conn.close()

        assert row is not None
        assert "session:test-session" in row[0]  # source
        assert row[1] == "conversation_pivot"  # type
        assert "memory search" in row[2]  # content
        assert row[3] is not None  # expires_at should be set

    def test_pivot_origin_owner_when_no_session_origin(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """WS-3: interactive terminal (no GENESIS_SESSION_ORIGIN) → owner.

        This is the only reachable case in production — the hook exits before
        this writer when GENESIS_CC_SESSION==1 (the only context that also sets
        GENESIS_SESSION_ORIGIN)."""
        monkeypatch.delenv("GENESIS_SESSION_ORIGIN", raising=False)
        db_path = self._make_db(tmp_path)

        _mod._record_pivot_observation(db_path, "s1", "topic", "trigger")

        conn = sqlite3.connect(str(db_path))
        origin = conn.execute("SELECT origin_class FROM observations").fetchone()[0]
        conn.close()
        assert origin == "owner"

    def test_pivot_origin_honors_valid_session_origin(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Defensive belt: an explicit valid GENESIS_SESSION_ORIGIN wins."""
        monkeypatch.setenv("GENESIS_SESSION_ORIGIN", "external_untrusted")
        db_path = self._make_db(tmp_path)

        _mod._record_pivot_observation(db_path, "s1", "topic", "trigger")

        conn = sqlite3.connect(str(db_path))
        origin = conn.execute("SELECT origin_class FROM observations").fetchone()[0]
        conn.close()
        assert origin == "external_untrusted"

    def test_pivot_origin_falls_back_on_garbage_session_origin(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """A typo'd/invalid origin must not be written — fail-closed to owner."""
        monkeypatch.setenv("GENESIS_SESSION_ORIGIN", "not-a-real-origin")
        db_path = self._make_db(tmp_path)

        _mod._record_pivot_observation(db_path, "s1", "topic", "trigger")

        conn = sqlite3.connect(str(db_path))
        origin = conn.execute("SELECT origin_class FROM observations").fetchone()[0]
        conn.close()
        assert origin == "owner"


class TestHarnessEnvelopeFiltering:
    """#16: harness-injected prompts must not be recorded as pivots."""

    def test_detects_task_notification(self) -> None:
        assert _mod._is_harness_envelope(
            "<task-notification><task-id>abc</task-id></task-notification>"
        )

    def test_detects_system_reminder(self) -> None:
        assert _mod._is_harness_envelope("<system-reminder>do the thing</system-reminder>")

    def test_detects_local_command(self) -> None:
        assert _mod._is_harness_envelope("<local-command-stdout>output</local-command-stdout>")
        assert _mod._is_harness_envelope("<local-command-caveat>note</local-command-caveat>")

    def test_detects_slash_command(self) -> None:
        assert _mod._is_harness_envelope("<command-name>/compact</command-name>")
        assert _mod._is_harness_envelope("<command-flag>--all</command-flag>")

    def test_detects_with_leading_whitespace(self) -> None:
        assert _mod._is_harness_envelope("\n  <task-notification>x</task-notification>")

    def test_detects_peer_message(self) -> None:
        """A peer session's message is not the owner's pivot (turn_kind)."""
        assert _mod._is_harness_envelope(
            '<cross-session-message from="uds:x" from-name="b-7">hi</cross-session-message>'
        )

    def test_detects_cross_session_notices(self) -> None:
        assert _mod._is_harness_envelope("[Cross-session idle notice] a peer went idle")
        assert _mod._is_harness_envelope("[Cross-session delivery notice] delivered")

    def test_owner_text_around_a_notification_is_not_an_envelope(self) -> None:
        """Only a WHOLE notification is the harness's; typed text after it is the owner's."""
        note = "<task-notification><task-id>abc</task-id></task-notification>"
        assert not _mod._is_harness_envelope(note + "\nand fix the build")

    def test_side_agent_note_is_still_recorded(self) -> None:
        """Tracked separately (a relayed note is the owner's to forward)."""
        assert not _mod._is_harness_envelope("Here is a note offered by a side agent:\n\nx")

    def test_ambient_fold_skips_a_peer_message(self, monkeypatch) -> None:
        """The fold uses the same predicate, so a peer turn is never folded."""
        import genesis.session_awareness as sa

        calls: list = []
        monkeypatch.setattr(sa, "hook_fold", lambda **kw: calls.append(kw), raising=False)
        monkeypatch.delenv("GENESIS_SESSION_AWARENESS_DISABLED", raising=False)
        peer = '<cross-session-message from-name="b-7">recall reranker</cross-session-message>'
        _mod._ambient_fold([0.1, 0.2], "sess-fold", peer, [])
        assert calls == []
        _mod._ambient_fold([0.1, 0.2], "sess-fold", "recall reranker decision", [])
        assert len(calls) == 1

    def test_false_for_genuine_user_prompt(self) -> None:
        assert not _mod._is_harness_envelope("fix the executor pipeline bug")
        # A user prompt that merely mentions a tag mid-text is NOT an envelope
        assert not _mod._is_harness_envelope("can you look into the <foo> tag handling?")

    def test_update_trail_skips_harness_prompt(self, tmp_path: Path) -> None:
        """A harness turn records no pivot, no observation, and no trail state."""
        with patch.object(_mod, "_TRAIL_DIR", tmp_path), \
             patch.object(_mod, "_DB_PATH", tmp_path / "fake.db"):
            result = _update_and_format_trail(
                "s_harness", ["task", "notification"],
                "<task-notification><task-id>abc</task-id></task-notification>",
            )
            assert result is None
            # No pivot recorded and msg_count not incremented for a harness turn
            trail = _load_trail("s_harness")
            assert trail.get("pivots", []) == []
            assert trail.get("msg_count", 0) == 0
            # No observation DB written
            assert not (tmp_path / "fake.db").exists()
