"""Entity resolution for Genesis memory system.

Three capabilities:
1. **Surface form normalization** — alias expansion at ingestion time
2. **Dedup candidate discovery** — find near-duplicate memories via Qdrant
3. **Semantic overlap checking** — LLM classification of candidate pairs
4. **Audit logging** — every resolution action logged for post-hoc review

Used by the dream cycle entity resolution phase and the store pipeline.

NAMING NOTE: "entity" here means a near-duplicate MEMORY PAIR, not a
typed entity node — those live in the entity layer (``entity_registry``
/ ``db/crud/entities.py``, WS-H Pillar 2), which uses only
``normalize_content`` from this module.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections import Counter

    import aiosqlite
    from qdrant_client import QdrantClient

    from genesis.routing.router import Router

logger = logging.getLogger(__name__)

# ── Configuration ────────────────────────────────────────────────────────

DEDUP_THRESHOLD: float = 0.92
AUTO_MERGE_THRESHOLD: float = 0.95
LLM_CHECK_FLOOR: float = 0.85
MAX_ENTITY_CHECKS_PER_RUN: int = 50
CALL_SITE_ID: str = "dream_cycle_entity_check"

# Evidence gate for auto-merge (spec ③). A ≥0.95-cosine pair auto-merges only
# when its multi-signal evidence strength clears this floor; below it, the pair
# is flagged for review instead of being silently deprecated. Calibrated
# against 1727 historical auto-merges: at 0.30 the gate blocks ~5% of merges,
# entirely within the 0.95–0.96 suspect band, and never blocks a ≥0.98
# near-identical pair (see PR for the calibration replay).
EVIDENCE_THRESHOLD: float = 0.30

# Candidate search (#6021). The scan runs tens of thousands of searches back to
# back on the shared client, whose request limit is 5 s; one stalled search used
# to end the whole phase. Each search is tried SEARCH_ATTEMPTS times, waiting
# SEARCH_RETRY_WAITS between tries (about 20 s at worst, limit included). A
# search that still fails is counted and skipped. The scan stops, by raising,
# when SEARCH_FAILURE_STREAK_LIMIT such searches come in a row (the store is
# down) or when SEARCH_FAILURE_TOTAL_LIMIT have been skipped in one run (the
# store is failing on and off). The second bound is what keeps a degraded store
# from stretching the phase by 20 s a point: ten skips add about three minutes.
# A search rescued by a retry counts toward neither bound (#6090).
SEARCH_ATTEMPTS: int = 3
SEARCH_RETRY_WAITS: tuple[float, ...] = (1.0, 3.0)
SEARCH_FAILURE_STREAK_LIMIT: int = 3
SEARCH_FAILURE_TOTAL_LIMIT: int = 10

_ALIAS_PATH = Path(
    os.environ.get(
        "GENESIS_ENTITY_ALIASES",
        os.path.expanduser("~/.genesis/config/entity_aliases.yaml"),
    )
)

_SEED_ALIASES = """\
# Entity alias dictionary for surface form normalization.
# Canonical form on the right, aliases on the left.
# The 'discovered' section is read like 'aliases'; nothing writes it today.
# Aliases shape entity keys only; stored memory text is never rewritten.
aliases:
  "CC": "Claude Code"
  "claude-code": "Claude Code"
discovered: {}
"""

# ── Surface Form Normalization ───────────────────────────────────────────

_alias_cache: dict[str, str] | None = None
_alias_cache_mtime: float = 0.0


def load_aliases() -> dict[str, str]:
    """Load alias dictionary from YAML, cached with mtime check.

    Creates a seed file on first call if none exists. Returns empty dict
    on any error (normalization is best-effort).
    """
    global _alias_cache, _alias_cache_mtime

    if not _ALIAS_PATH.exists():
        try:
            _ALIAS_PATH.parent.mkdir(parents=True, exist_ok=True)
            _ALIAS_PATH.write_text(_SEED_ALIASES)
            logger.info("Created seed entity aliases at %s", _ALIAS_PATH)
        except OSError:
            logger.debug("Cannot create alias file", exc_info=True)
            return {}

    try:
        mtime = _ALIAS_PATH.stat().st_mtime
    except OSError:
        return _alias_cache or {}

    if _alias_cache is not None and mtime == _alias_cache_mtime:
        return _alias_cache

    try:
        import yaml

        data = yaml.safe_load(_ALIAS_PATH.read_text()) or {}
        aliases: dict[str, str] = {}
        for section in ("aliases", "discovered"):
            section_data = data.get(section)
            if isinstance(section_data, dict):
                aliases.update(
                    {str(k): str(v) for k, v in section_data.items()}
                )
        _alias_cache = aliases
        _alias_cache_mtime = mtime
        return aliases
    except Exception:
        logger.debug("Failed to load entity aliases", exc_info=True)
        return _alias_cache or {}


# An alias counts as a prose word only when nothing identifier-like touches it.
# Before it: the start, whitespace, an opening bracket or quote (straight or
# curly), markdown '*', or an en/em dash. After it: the end, whitespace, a
# closing bracket or quote, '*', a dash or hyphen ('CC-session' and 'cc-4' both
# expand, so case never splits an entity key), or a run of sentence punctuation
# ('.', '?!', '...') followed by the end, whitespace or a closer. So paths, file
# names, flags, URLs, env vars and dotted names ("src/genesis/cc/x.py",
# "~/.genesis/cc-tmp", "cc.py", "--cc", "?cc=1", "$CC", "cc@host",
# "cc:quota") keep their literal text. (Owner rulings 2026-12-09.)
_PROSE_BEFORE = r"(?<![^\s(\[\"'\u201c\u2018*\u2013\u2014<])"
_PROSE_CLOSERS = "\\s)\\]\"'\u201d\u2019*\u2013\u2014>"
_PROSE_AFTER = (
    r"(?=$|[" + _PROSE_CLOSERS + r"\u2010\u2011-]|[.,;:!?\u2026]+(?:$|[" + _PROSE_CLOSERS + r"]))"
)


@functools.lru_cache(maxsize=8)
def _alias_patterns(items: tuple[tuple[str, str], ...]) -> tuple[tuple[re.Pattern[str], str], ...]:
    return tuple(
        (re.compile(_PROSE_BEFORE + re.escape(alias) + _PROSE_AFTER, re.IGNORECASE), canonical)
        for alias, canonical in items
        if alias != canonical
    )


def normalize_content(content: str, aliases: dict[str, str] | None = None) -> str:
    """Replace known surface forms with canonical names, in prose only.

    Case-insensitive. An alias expands only where it stands as a prose word
    (see ``_PROSE_BEFORE``/``_PROSE_AFTER``): literal identifiers must
    round-trip, because these keys are matched against what sessions type.
    A hyphen after the alias counts as prose in any case ("CC-session",
    "cc-4"), so case never splits an entity key. Used for
    entity name keys and session keywords; stored memory text is kept as
    written (``MemoryStore`` no longer calls this).
    """
    if aliases is None:
        aliases = load_aliases()
    if not aliases:
        return content
    for pattern, canonical in _alias_patterns(tuple(aliases.items())):
        content = pattern.sub(lambda _m, c=canonical: c, content)
    return content


def legacy_normalize_content(content: str, aliases: dict[str, str] | None = None) -> str:
    """The pre-2026-12 rule (``\\b`` boundaries, which also rewrote paths).

    Kept ONLY so ``MemoryStore`` dedup still finds rows stored in that form,
    until the stored-text repair restores them; then delete it.
    """
    if aliases is None:
        aliases = load_aliases()
    for alias, canonical in aliases.items():
        if alias == canonical:
            continue
        content = re.sub(r"\b" + re.escape(alias) + r"\b", canonical, content, flags=re.IGNORECASE)
    return content


# ── Dedup Candidate Discovery ────────────────────────────────────────────


def searches_failed(failures: Counter[str]) -> int:
    """How many vector searches ``failures`` has counted (``search/<error>`` keys)."""
    return sum(n for key, n in failures.items() if key.startswith("search/"))


async def find_dedup_candidates(
    qdrant: QdrantClient,
    points: list[dict],
    vectors: dict[str, list[float]],
    *,
    threshold: float = DEDUP_THRESHOLD,
    max_candidates_per_point: int = 5,
    collection: str = "episodic_memory",
    failures: Counter[str] | None = None,
) -> list[tuple[dict, dict, float]]:
    """Find near-duplicate pairs using Qdrant similarity search.

    Returns list of ``(point_a, point_b, cosine_score)`` tuples.
    Deduplicates pairs so ``(A, B)`` and ``(B, A)`` only appear once.

    A search that fails every attempt is counted in ``failures`` (key
    ``search/<exception class>``) and its point is skipped, so the result can
    be incomplete exactly when ``failures`` gained a ``search/`` entry. With no
    ``failures`` counter there is nowhere to record a skip, so the error
    propagates instead. The scan stops by raising after
    ``SEARCH_FAILURE_STREAK_LIMIT`` failed searches in a row, or once
    ``failures`` holds ``SEARCH_FAILURE_TOTAL_LIMIT`` of them, which counts
    every call that shares the counter.

    The inner loop is synchronous Qdrant I/O and runs via
    ``asyncio.to_thread`` to avoid blocking the event loop.
    """
    import asyncio

    return await asyncio.to_thread(
        _find_dedup_candidates_sync,
        qdrant, points, vectors,
        threshold=threshold,
        max_candidates_per_point=max_candidates_per_point,
        collection=collection,
        failures=failures,
    )


def _find_dedup_candidates_sync(
    qdrant: QdrantClient,
    points: list[dict],
    vectors: dict[str, list[float]],
    *,
    threshold: float,
    max_candidates_per_point: int,
    collection: str,
    failures: Counter[str] | None = None,
) -> list[tuple[dict, dict, float]]:
    """Synchronous inner loop for dedup candidate discovery."""
    from genesis.qdrant import collections as qdrant_ops

    seen_pairs: set[tuple[str, str]] = set()
    candidates: list[tuple[dict, dict, float]] = []
    failed_in_a_row = 0

    for point in points:
        pid = point["id"]
        vec = vectors.get(pid)
        if vec is None:
            continue

        hits = None
        error: Exception | None = None
        for attempt in range(SEARCH_ATTEMPTS):
            try:
                hits = qdrant_ops.search(
                    qdrant,
                    collection=collection,
                    query_vector=vec,
                    limit=max_candidates_per_point + 1,  # +1 for self-match
                )
                error = None
                break
            except Exception as exc:
                error = exc
                if attempt + 1 < SEARCH_ATTEMPTS:
                    # The only record of a search a retry rescued.
                    logger.info(
                        "Dedup candidate search for %s failed on try %d of %d (%s); retrying",
                        pid, attempt + 1, SEARCH_ATTEMPTS, type(exc).__name__,
                    )
                    time.sleep(SEARCH_RETRY_WAITS[min(attempt, len(SEARCH_RETRY_WAITS) - 1)])
        if error is not None:
            if failures is None:
                raise error
            failures[f"search/{type(error).__name__}"] += 1
            failed_in_a_row += 1
            # ``failures`` belongs to the caller and spans its whole run, so the
            # total holds across the per-chunk calls; the streak does not.
            skipped = searches_failed(failures)
            if (
                failed_in_a_row >= SEARCH_FAILURE_STREAK_LIMIT
                or skipped >= SEARCH_FAILURE_TOTAL_LIMIT
            ):
                raise error
            logger.warning(
                "Dedup candidate search for %s failed %d times; skipping this point",
                pid, SEARCH_ATTEMPTS, exc_info=error,
            )
            continue
        failed_in_a_row = 0

        for hit in hits:
            hid = hit["id"]
            if hid == pid:
                continue  # self-match
            if hit["score"] < threshold:
                continue

            pair_key = tuple(sorted((pid, hid)))
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)

            # Build point_b from hit data
            point_b = {"id": hid, "payload": hit.get("payload", {})}
            candidates.append((point, point_b, hit["score"]))

    return candidates


# ── Evidence Gate (spec ③) ───────────────────────────────────────────────


def _parse_created_at(payload: dict) -> datetime | None:
    """Parse a payload's ``created_at`` ISO timestamp; None on absence/garbage."""
    ts = payload.get("created_at")
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def compute_evidence_strength(
    payload_a: dict,
    payload_b: dict,
    cosine: float,
) -> tuple[float, dict[str, Any]]:
    """Multi-signal evidence score in ``[0, 1]`` for an auto-merge candidate.

    Higher = safer to auto-merge. The auto-merge gate flags (not merges) a
    pair whose strength is below :data:`EVIDENCE_THRESHOLD`.

    Coincident-weakness design (calibrated against 1727 historical merges):
    cosine is the dominant term so near-identical text keeps a strong floor and
    always clears the gate regardless of the other signals. Temporal closeness
    and confidence are *capped* modifiers — neither can block on its own; only
    coincident weakness (e.g. floor cosine AND far apart) drops below the gate.
    The load-bearing factor is an intentional bar-raiser (a heavily-retrieved
    memory needs more corroboration before deprecation), not a "weakness".
    Absent payload fields resolve to neutral and never block on their own (so
    sparse payloads keep merging as before).

    Returns ``(strength, signals)`` where ``signals`` is an audit-friendly
    breakdown (cosine, temporal distance in days, mean confidence, max
    retrieved_count).
    """
    def clamp01(x: float) -> float:
        return max(0.0, min(1.0, x))

    conf_a = payload_a.get("confidence")
    conf_b = payload_b.get("confidence")
    conf_a = 0.5 if conf_a is None else conf_a
    conf_b = 0.5 if conf_b is None else conf_b
    conf_mean = (conf_a + conf_b) / 2.0

    rc_max = max(payload_a.get("retrieved_count") or 0,
                 payload_b.get("retrieved_count") or 0)

    dt_a = _parse_created_at(payload_a)
    dt_b = _parse_created_at(payload_b)
    if dt_a is not None and dt_b is not None:
        dt_days: float | None = abs((dt_a - dt_b).total_seconds()) / 86400.0
        s_temporal = clamp01(1.0 - dt_days / 30.0)  # 0d→1, 30d→0
    else:
        dt_days = None
        s_temporal = 0.7  # unknown timestamps → mildly supportive (neutral)

    s_cos = clamp01((cosine - 0.95) / 0.045)   # 0.95→0, 0.995→1 (dominant)
    s_conf = clamp01((conf_mean - 0.5) / 0.4)  # 0.5(default)→0, 0.9→1
    s_load = 1.0 if rc_max < 5 else 0.5        # heavily-retrieved → raise the bar

    strength = clamp01(
        0.45 * s_cos + 0.25 * s_temporal + 0.15 * s_conf + 0.15 * s_load
    )
    signals = {
        "cosine": round(cosine, 4),
        "dt_days": round(dt_days, 2) if dt_days is not None else None,
        "conf_mean": round(conf_mean, 3),
        "retrieved_count_max": rc_max,
    }
    return strength, signals


def pick_duplicate_survivor(
    id_a: str,
    payload_a: dict,
    dt_a: datetime,
    id_b: str,
    payload_b: dict,
    dt_b: datetime,
) -> tuple[str, str]:
    """Pick ``(survivor_id, deprecated_id)`` for a CONFIRMED-DUPLICATE pair.

    Prefers the more-retrieved (load-bearing) memory as survivor even when it is
    the older one — duplicates carry ~identical content, so we keep the
    established memory rather than deprecating one that is actively used. Ties
    break to the newer memory (prior behavior).

    For duplicate paths only (auto_merge / llm_merge). The contradiction /
    succeeded_by path keeps temporal survivorship (newer supersedes older) and
    must NOT be routed through here.
    """
    rc_a = payload_a.get("retrieved_count") or 0
    rc_b = payload_b.get("retrieved_count") or 0
    if rc_a > rc_b:
        return id_a, id_b
    if rc_b > rc_a:
        return id_b, id_a
    return (id_a, id_b) if dt_a >= dt_b else (id_b, id_a)


# ── Semantic Overlap Checker ─────────────────────────────────────────────

_OVERLAP_PROMPT = """\
Compare these two memories. Respond with JSON only, no other text:
{{"relationship": "duplicate|contradicts|distinct", "reasoning": "one sentence"}}

- "duplicate": same information, possibly reworded
- "contradicts": same topic but conflicting claims (different numbers, opposite conclusions)
- "distinct": related but genuinely different information

Memory A:
{content_a}

Memory B:
{content_b}"""


async def check_semantic_overlap(
    router: Router,
    content_a: str,
    content_b: str,
) -> dict[str, Any]:
    """Quick LLM check for semantic overlap or contradiction.

    Returns ``{"relationship": str, "reasoning": str}`` or a fallback
    dict on error.
    """
    prompt = _OVERLAP_PROMPT.format(
        content_a=content_a[:1500],
        content_b=content_b[:1500],
    )
    try:
        result = await router.route_call(
            CALL_SITE_ID,
            [{"role": "user", "content": prompt}],
            suppress_dead_letter=True,
        )
        if not result.success:
            logger.warning("Entity check LLM call failed: %s", result.error)
            return {"relationship": "distinct", "reasoning": f"LLM error: {result.error}", "error": "provider"}

        text = (result.content or "").strip()
        # Strip markdown fence if present
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        data = json.loads(text)
        rel = data.get("relationship")
        if rel not in ("duplicate", "contradicts", "distinct"):
            return {"relationship": "distinct", "reasoning": "invalid relationship", "error": "response"}
        return {"relationship": rel, "reasoning": data.get("reasoning", "")}
    except Exception:
        logger.debug("Entity check parse/call error", exc_info=True)
        return {"relationship": "distinct", "reasoning": "parse error — defaulting to distinct", "error": "check"}


# ── Audit Logger ─────────────────────────────────────────────────────────


async def log_resolution(
    db: aiosqlite.Connection,
    *,
    run_id: str,
    action: str,
    memory_id_a: str,
    memory_id_b: str,
    content_a: str | None = None,
    content_b: str | None = None,
    cosine_score: float | None = None,
    llm_verdict: str | None = None,
    llm_reasoning: str | None = None,
    survivor_id: str | None = None,
) -> bool:
    """Write an entity resolution action to the audit trail.

    Return whether the audit was persisted. Failures leave the decision intact.
    """
    try:
        await db.execute(
            """INSERT INTO entity_resolution_audit
               (run_id, action, memory_id_a, memory_id_b, content_a, content_b,
                cosine_score, llm_verdict, llm_reasoning, survivor_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                action,
                memory_id_a,
                memory_id_b,
                (content_a or "")[:5000],
                (content_b or "")[:5000],
                cosine_score,
                llm_verdict,
                llm_reasoning,
                survivor_id,
                datetime.now(UTC).isoformat(),
            ),
        )
        await db.commit()
        return True
    except Exception:
        logger.debug("Failed to log entity resolution action", exc_info=True)
        return False
