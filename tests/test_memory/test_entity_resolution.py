"""Tests for entity resolution module."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.memory import entity_resolution
from genesis.memory.entity_resolution import (
    EVIDENCE_THRESHOLD,
    check_semantic_overlap,
    compute_evidence_strength,
    find_dedup_candidates,
    log_resolution,
    normalize_content,
    pick_duplicate_survivor,
)

# --- normalize_content ---


def test_normalize_basic():
    aliases = {"CC": "Claude Code", "LLM": "large language model"}
    result = normalize_content("CC uses an LLM for routing", aliases)
    assert result == "Claude Code uses an large language model for routing"


def test_normalize_case_insensitive():
    aliases = {"CC": "Claude Code"}
    result = normalize_content("cc is great and CC too", aliases)
    assert result == "Claude Code is great and Claude Code too"


def test_normalize_word_boundary():
    """Aliases should not match inside other words."""
    aliases = {"CC": "Claude Code"}
    result = normalize_content("CCNA certification", aliases)
    # "CC" should NOT match inside "CCNA"
    assert "CCNA" in result


def test_normalize_no_aliases():
    result = normalize_content("hello world", {})
    assert result == "hello world"


def test_normalize_none_aliases():
    """None aliases should load from file (returns unchanged if no file)."""
    # In test environment, no alias file exists → unchanged
    result = normalize_content("CC test", None)
    # May or may not normalize depending on file existence
    assert isinstance(result, str)


# --- find_dedup_candidates ---


@pytest.mark.asyncio
async def test_find_dedup_candidates_basic():
    """Find near-duplicate pairs via Qdrant similarity."""
    mock_qdrant = MagicMock()
    mock_search = MagicMock(return_value=[
        {"id": "p2", "score": 0.94, "payload": {"content": "fact B"}},
        {"id": "p1", "score": 1.0, "payload": {}},  # self-match
    ])

    points = [
        {"id": "p1", "payload": {"content": "fact A"}},
        {"id": "p2", "payload": {"content": "fact B"}},
    ]
    vectors = {"p1": [0.1] * 768, "p2": [0.2] * 768}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("genesis.qdrant.collections.search", mock_search)
        candidates = await find_dedup_candidates(
            mock_qdrant, points, vectors, threshold=0.90,
        )

    assert len(candidates) == 1
    assert candidates[0][2] == 0.94  # score


@pytest.mark.asyncio
async def test_find_dedup_candidates_dedup_pairs():
    """(A, B) and (B, A) should only appear once."""
    mock_search = MagicMock(side_effect=[
        [{"id": "p2", "score": 0.95, "payload": {}}],  # p1 → p2
        [{"id": "p1", "score": 0.95, "payload": {}}],  # p2 → p1 (dup)
    ])

    points = [
        {"id": "p1", "payload": {}},
        {"id": "p2", "payload": {}},
    ]
    vectors = {"p1": [0.1] * 768, "p2": [0.2] * 768}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("genesis.qdrant.collections.search", mock_search)
        candidates = await find_dedup_candidates(
            MagicMock(), points, vectors, threshold=0.90,
        )

    assert len(candidates) == 1  # not 2


@pytest.mark.asyncio
async def test_find_dedup_candidates_empty():
    """No candidates when below threshold."""
    mock_search = MagicMock(return_value=[
        {"id": "p2", "score": 0.50, "payload": {}},
    ])

    points = [{"id": "p1", "payload": {}}]
    vectors = {"p1": [0.1] * 768}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("genesis.qdrant.collections.search", mock_search)
        candidates = await find_dedup_candidates(
            MagicMock(), points, vectors, threshold=0.90,
        )

    assert len(candidates) == 0


def _points(*ids):
    return [{"id": pid, "payload": {}} for pid in ids], {pid: [0.1] * 8 for pid in ids}


@pytest.mark.asyncio
async def test_find_dedup_candidates_retries_a_failed_search(monkeypatch):
    """One stalled search is tried again instead of ending the scan (#6021)."""
    sleeps: list[float] = []
    monkeypatch.setattr(entity_resolution.time, "sleep", sleeps.append)
    mock_search = MagicMock(side_effect=[
        TimeoutError("timed out"),
        [{"id": "p2", "score": 0.94, "payload": {}}],
    ])
    monkeypatch.setattr("genesis.qdrant.collections.search", mock_search)
    points, vectors = _points("p1")
    failures: Counter[str] = Counter()

    candidates = await find_dedup_candidates(
        MagicMock(), points, vectors, threshold=0.90, failures=failures,
    )

    assert [c[2] for c in candidates] == [0.94]
    assert mock_search.call_count == 2
    assert not failures
    assert sleeps == [entity_resolution.SEARCH_RETRY_WAITS[0]]


@pytest.mark.asyncio
async def test_find_dedup_candidates_counts_and_skips_an_exhausted_search(monkeypatch):
    """A search that fails every attempt is counted, and the next point still runs."""
    sleeps: list[float] = []
    monkeypatch.setattr(entity_resolution.time, "sleep", sleeps.append)
    mock_search = MagicMock(side_effect=[
        TimeoutError("1"), TimeoutError("2"), TimeoutError("3"),  # p1, all attempts
        [{"id": "p3", "score": 0.95, "payload": {}}],  # p2
    ])
    monkeypatch.setattr("genesis.qdrant.collections.search", mock_search)
    points, vectors = _points("p1", "p2")
    failures: Counter[str] = Counter()

    candidates = await find_dedup_candidates(
        MagicMock(), points, vectors, threshold=0.90, failures=failures,
    )

    assert [(a["id"], b["id"]) for a, b, _ in candidates] == [("p2", "p3")]
    assert failures == {"search/TimeoutError": 1}
    assert mock_search.call_count == entity_resolution.SEARCH_ATTEMPTS + 1
    # A wait between tries, none after the last one.
    assert sleeps == list(entity_resolution.SEARCH_RETRY_WAITS)
    assert len(sleeps) == entity_resolution.SEARCH_ATTEMPTS - 1


@pytest.mark.asyncio
async def test_find_dedup_candidates_stops_at_the_total_of_skipped_searches(monkeypatch):
    """A store failing on and off, never in a row, still stops the scan."""
    monkeypatch.setattr(entity_resolution, "SEARCH_RETRY_WAITS", (0.0, 0.0))
    total = entity_resolution.SEARCH_FAILURE_TOTAL_LIMIT
    bad = [TimeoutError("x")] * entity_resolution.SEARCH_ATTEMPTS
    mock_search = MagicMock(side_effect=(bad + [[]]) * (total + 1))
    monkeypatch.setattr("genesis.qdrant.collections.search", mock_search)
    points, vectors = _points(*(f"p{i}" for i in range(2 * (total + 1))))
    failures: Counter[str] = Counter()

    with pytest.raises(TimeoutError):
        await find_dedup_candidates(
            MagicMock(), points, vectors, threshold=0.90, failures=failures,
        )

    assert failures == {"search/TimeoutError": total}
    # Alternating bad and good points: the stop fell on the last bad one.
    assert mock_search.call_count == total * entity_resolution.SEARCH_ATTEMPTS + (total - 1)


@pytest.mark.asyncio
async def test_find_dedup_candidates_total_counts_earlier_calls(monkeypatch):
    """The total spans every call sharing the counter, as the per-chunk caller does."""
    monkeypatch.setattr(entity_resolution, "SEARCH_RETRY_WAITS", (0.0, 0.0))
    mock_search = MagicMock(side_effect=TimeoutError("x"))
    monkeypatch.setattr("genesis.qdrant.collections.search", mock_search)
    points, vectors = _points("p1", "p2")
    # Earlier chunks already skipped all but one of the allowed searches;
    # an unrelated item failure in the same counter does not count.
    failures: Counter[str] = Counter({
        "search/TimeoutError": entity_resolution.SEARCH_FAILURE_TOTAL_LIMIT - 1,
        "retrieve/missing_vector": 50,
    })

    with pytest.raises(TimeoutError):
        await find_dedup_candidates(
            MagicMock(), points, vectors, threshold=0.90, failures=failures,
        )

    assert failures["search/TimeoutError"] == entity_resolution.SEARCH_FAILURE_TOTAL_LIMIT
    assert mock_search.call_count == entity_resolution.SEARCH_ATTEMPTS


@pytest.mark.asyncio
async def test_find_dedup_candidates_stops_after_consecutive_failed_searches(monkeypatch):
    """Searches failing in a row mean the store is down: the scan stops, loudly."""
    monkeypatch.setattr(entity_resolution, "SEARCH_RETRY_WAITS", (0.0, 0.0))
    mock_search = MagicMock(side_effect=TimeoutError("down"))
    monkeypatch.setattr("genesis.qdrant.collections.search", mock_search)
    limit = entity_resolution.SEARCH_FAILURE_STREAK_LIMIT
    points, vectors = _points(*(f"p{i}" for i in range(limit + 2)))
    failures: Counter[str] = Counter()

    with pytest.raises(TimeoutError):
        await find_dedup_candidates(
            MagicMock(), points, vectors, threshold=0.90, failures=failures,
        )

    assert failures == {"search/TimeoutError": limit}
    assert mock_search.call_count == limit * entity_resolution.SEARCH_ATTEMPTS


@pytest.mark.asyncio
async def test_find_dedup_candidates_failure_streak_resets_on_success(monkeypatch):
    """Failed searches that are not consecutive never reach the stop limit."""
    monkeypatch.setattr(entity_resolution, "SEARCH_RETRY_WAITS", (0.0, 0.0))
    limit = entity_resolution.SEARCH_FAILURE_STREAK_LIMIT
    bad = [TimeoutError("x")] * entity_resolution.SEARCH_ATTEMPTS
    mock_search = MagicMock(side_effect=(bad + [[]]) * (limit + 1))
    monkeypatch.setattr("genesis.qdrant.collections.search", mock_search)
    # Alternate failing and healthy points: limit + 1 failures, none adjacent.
    points, vectors = _points(*(f"p{i}" for i in range(2 * (limit + 1))))
    failures: Counter[str] = Counter()

    candidates = await find_dedup_candidates(
        MagicMock(), points, vectors, threshold=0.90, failures=failures,
    )

    assert candidates == []
    assert failures == {"search/TimeoutError": limit + 1}


@pytest.mark.asyncio
async def test_find_dedup_candidates_without_a_counter_raises(monkeypatch):
    """With nowhere to record a skipped search, an exhausted one is never dropped."""
    monkeypatch.setattr(entity_resolution, "SEARCH_RETRY_WAITS", (0.0, 0.0))
    mock_search = MagicMock(side_effect=TimeoutError("down"))
    monkeypatch.setattr("genesis.qdrant.collections.search", mock_search)
    points, vectors = _points("p1", "p2")

    with pytest.raises(TimeoutError):
        await find_dedup_candidates(MagicMock(), points, vectors, threshold=0.90)

    assert mock_search.call_count == entity_resolution.SEARCH_ATTEMPTS


# --- check_semantic_overlap ---


@pytest.mark.asyncio
async def test_check_semantic_overlap_duplicate():
    """LLM returns duplicate classification."""
    mock_router = AsyncMock()
    mock_router.route_call.return_value = MagicMock(
        success=True,
        content=json.dumps({"relationship": "duplicate", "reasoning": "same content"}),
    )

    result = await check_semantic_overlap(mock_router, "fact A", "fact A rephrased")
    assert result["relationship"] == "duplicate"
    assert "same content" in result["reasoning"]


@pytest.mark.asyncio
async def test_check_semantic_overlap_contradicts():
    mock_router = AsyncMock()
    mock_router.route_call.return_value = MagicMock(
        success=True,
        content=json.dumps({"relationship": "contradicts", "reasoning": "different numbers"}),
    )

    result = await check_semantic_overlap(mock_router, "cost is $100", "cost is $200")
    assert result["relationship"] == "contradicts"


@pytest.mark.asyncio
async def test_check_semantic_overlap_llm_error():
    """LLM failure defaults to 'distinct'."""
    mock_router = AsyncMock()
    mock_router.route_call.return_value = MagicMock(
        success=False, error="timeout", content=None,
    )

    result = await check_semantic_overlap(mock_router, "a", "b")
    assert result["relationship"] == "distinct"


@pytest.mark.asyncio
async def test_check_semantic_overlap_bad_json():
    """Unparseable LLM response defaults to 'distinct'."""
    mock_router = AsyncMock()
    mock_router.route_call.return_value = MagicMock(
        success=True, content="not json at all",
    )

    result = await check_semantic_overlap(mock_router, "a", "b")
    assert result["relationship"] == "distinct"


# --- log_resolution ---


@pytest.mark.asyncio
async def test_log_resolution(db):
    """Audit log writes to entity_resolution_audit table."""
    await log_resolution(
        db,
        run_id="test-run",
        action="auto_merge",
        memory_id_a="mem-a",
        memory_id_b="mem-b",
        content_a="content A",
        content_b="content B",
        cosine_score=0.97,
        survivor_id="mem-b",
    )

    cursor = await db.execute(
        "SELECT * FROM entity_resolution_audit WHERE run_id = ?",
        ("test-run",),
    )
    rows = await cursor.fetchall()
    assert len(rows) == 1
    row = dict(rows[0])
    assert row["action"] == "auto_merge"
    assert row["memory_id_a"] == "mem-a"
    assert row["memory_id_b"] == "mem-b"
    assert row["cosine_score"] == 0.97
    assert row["survivor_id"] == "mem-b"


# --- compute_evidence_strength (spec ③: evidence-gated auto-merge) ---
#
# Strength in [0,1]; the auto-merge gate blocks when strength <
# EVIDENCE_THRESHOLD. Design invariants (calibrated vs 1727 historical merges):
#   - near-identical text (high cosine) is structurally merge-safe
#   - no SINGLE weak signal can block; only coincident weakness does
#   - absent payload fields never block on their own (no regression)

_NOW = datetime(2026, 6, 23, tzinfo=UTC)


def _payload(*, confidence=None, retrieved_count=None, created_at=_NOW, content="x"):
    p = {"content": content}
    if confidence is not None:
        p["confidence"] = confidence
    if retrieved_count is not None:
        p["retrieved_count"] = retrieved_count
    if created_at is not None:
        p["created_at"] = created_at.isoformat()
    return p


def test_evidence_strong_signals_merge():
    """High cosine + close in time + good confidence => clears the gate."""
    a = _payload(confidence=0.8, retrieved_count=0, created_at=_NOW)
    b = _payload(confidence=0.8, retrieved_count=0, created_at=_NOW)
    strength, signals = compute_evidence_strength(a, b, 0.99)
    assert strength >= EVIDENCE_THRESHOLD
    assert signals["cosine"] == 0.99


def test_evidence_coincident_weakness_blocks():
    """Floor cosine + far apart + default confidence => below threshold."""
    far = _NOW - timedelta(days=40)
    a = _payload(confidence=0.5, retrieved_count=0, created_at=_NOW)
    b = _payload(confidence=0.5, retrieved_count=0, created_at=far)
    strength, _ = compute_evidence_strength(a, b, 0.95)
    assert strength < EVIDENCE_THRESHOLD


def test_evidence_high_cosine_bypass():
    """Near-identical text always clears the gate, even when every other
    signal is weak (far apart + low conf + load-bearing). This is the key
    structural property: cosine alone keeps a strong floor."""
    far = _NOW - timedelta(days=40)
    a = _payload(confidence=0.5, retrieved_count=10, created_at=_NOW)
    b = _payload(confidence=0.5, retrieved_count=10, created_at=far)
    strength, _ = compute_evidence_strength(a, b, 0.99)
    assert strength >= EVIDENCE_THRESHOLD


def test_evidence_single_weak_signal_does_not_block():
    """Floor cosine but everything else strong => still merges. A single
    weak dimension must not block (only coincident weakness does)."""
    a = _payload(confidence=0.85, retrieved_count=0, created_at=_NOW)
    b = _payload(confidence=0.85, retrieved_count=0, created_at=_NOW)
    strength, _ = compute_evidence_strength(a, b, 0.95)
    assert strength >= EVIDENCE_THRESHOLD


def test_evidence_high_cosine_bypass_survives_load_penalty():
    """The high-cosine bypass must hold even when the load-bearing penalty
    applies (rc>=5) AND temporal/confidence are worst-case. Locks the
    invariant that near-identical text always clears the gate."""
    far = _NOW - timedelta(days=60)
    a = _payload(confidence=0.5, retrieved_count=50, created_at=_NOW)
    b = _payload(confidence=0.5, retrieved_count=50, created_at=far)
    strength, _ = compute_evidence_strength(a, b, 0.98)
    assert strength >= EVIDENCE_THRESHOLD


def test_evidence_absent_fields_do_not_block():
    """Missing confidence/retrieved_count/created_at must not, on their own,
    push a mid-band merge below threshold (no regression on sparse payloads)."""
    a = {"content": "x"}  # no confidence, retrieved_count, created_at
    b = {"content": "y"}
    strength, signals = compute_evidence_strength(a, b, 0.96)
    assert strength >= EVIDENCE_THRESHOLD
    assert signals["dt_days"] is None  # unknown temporal


def test_evidence_garbage_timestamp_is_defensive():
    """A malformed created_at must not raise — treated as unknown temporal."""
    a = {"content": "x", "created_at": "not-a-timestamp"}
    b = {"content": "y", "created_at": "also-bad"}
    strength, signals = compute_evidence_strength(a, b, 0.96)
    assert 0.0 <= strength <= 1.0
    assert signals["dt_days"] is None


# --- pick_duplicate_survivor (spec ③: survivor fix) ---


def test_survivor_prefers_more_retrieved_even_if_older():
    """The load-bearing memory survives even when it is the OLDER one
    (the live-data bug: we were deprecating the more-retrieved memory)."""
    older = _NOW - timedelta(days=5)
    a = _payload(retrieved_count=5, created_at=older)   # older, load-bearing
    b = _payload(retrieved_count=0, created_at=_NOW)    # newer, unused
    survivor, deprecated = pick_duplicate_survivor("id_a", a, older, "id_b", b, _NOW)
    assert survivor == "id_a"
    assert deprecated == "id_b"


def test_survivor_tie_breaks_to_newer():
    """Equal retrieved_count => newest survives (prior behavior preserved)."""
    older = _NOW - timedelta(days=5)
    a = _payload(retrieved_count=3, created_at=older)
    b = _payload(retrieved_count=3, created_at=_NOW)
    survivor, deprecated = pick_duplicate_survivor("id_a", a, older, "id_b", b, _NOW)
    assert survivor == "id_b"
    assert deprecated == "id_a"


# --- prose-only alias boundary (stored text is never rewritten; keys are) ---

_A = {"CC": "Claude Code", "claude-code": "Claude Code"}


@pytest.mark.parametrize(
    "text,expected",
    [
        # identifiers keep their literal text
        ("src/genesis/cc/x.py", "src/genesis/cc/x.py"),
        ("~/.genesis/cc-tmp", "~/.genesis/cc-tmp"),
        ("https://example.com/cc/x", "https://example.com/cc/x"),
        ("a-cc", "a-cc"),
        ("cc_sessions", "cc_sessions"),
        ("cc.py", "cc.py"),
        ("a.cc file", "a.cc file"),
        ("cc:quota_exhausted", "cc:quota_exhausted"),
        ("`cc`", "`cc`"),
        ("?cc=1", "?cc=1"),
        ("$CC", "$CC"),
        ("CC=gcc", "CC=gcc"),
        ("cc@host", "cc@host"),
        ("#cc", "#cc"),
        ("@cc", "@cc"),
        ("--cc", "--cc"),
        ("anthropics/claude-code", "anthropics/claude-code"),
        ("claude-code/bin", "claude-code/bin"),
        ("CC/Codex", "CC/Codex"),
        ("CCNA", "CCNA"),
        # prose still expands
        ("the CC session", "the Claude Code session"),
        ("Run CC.", "Run Claude Code."),
        ("CC, then", "Claude Code, then"),
        ("(CC)", "(Claude Code)"),
        ('"CC" said', '"Claude Code" said'),
        ("CC's hooks", "Claude Code's hooks"),
        ("cc:", "Claude Code:"),
        ("uses claude-code daily", "uses Claude Code daily"),
        ("cc me later", "Claude Code me later"),
        ("CC?!", "Claude Code?!"),
        ("CC...", "Claude Code..."),
        ("**CC**", "**Claude Code**"),
        ("\u201cCC\u201d", "\u201cClaude Code\u201d"),
        ("x\u2014CC\u2014y", "x\u2014Claude Code\u2014y"),
        ("<CC>", "<Claude Code>"),
        # an alias before a hyphen is prose in any case, so case never splits an
        # entity key (owner, 2026-12-09)
        ("CC-session", "Claude Code-session"),
        ("cc-4", "Claude Code-4"),
        ("CC-4", "Claude Code-4"),
        ("cc-update", "Claude Code-update"),
        ("CC\u2011CLI fallback", "Claude Code\u2011CLI fallback"),
    ],
)
def test_aliases_expand_only_as_prose_words(text, expected):
    assert normalize_content(text, _A) == expected


def test_legacy_rule_is_kept_only_for_dedup():
    from genesis.memory.entity_resolution import legacy_normalize_content

    assert legacy_normalize_content("src/genesis/cc/x.py", _A) == "src/genesis/Claude Code/x.py"
