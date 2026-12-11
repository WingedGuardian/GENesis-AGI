"""Loop-closure funnel aggregations — READ-ONLY.

Per-artifact "is the self-learning loop closed?" funnel —
captured → surfaced/invoked → actuated → measured → leak — computed entirely
from existing tables. No writes, no schema changes. Powers the
``loop_closure_status`` MCP tool (the self-learning health surface, which
subsumes ``self_improvement_status``).

The point is honest accounting: a thing that is *captured* but never *acted on*
or *measured* is a leak — work/learning that fell through the cracks. These
queries count exactly that, per artifact, so the operator (and Genesis) can see
where the loop is open.

"Stale" thresholds are passed in by the caller (ISO cutoff) so these functions
stay deterministic and unit-testable — no wall-clock inside the query layer.
All ``created_at`` writers use ``datetime.now(UTC).isoformat()`` (fixed-width,
same zone), so the lexicographic ``created_at < ?`` compare == chronological.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import aiosqlite

# Canonical staleness cutoff: a discovered item still un-actuated after this
# long is counted as a leak ("work goes here to die"). Shared by the
# loop_closure_status MCP tool and the J-9 noise dimension — callers derive
# their ISO ``stale_before`` cutoff from it (the query layer itself stays
# deterministic; no wall-clock in here). 14d mirrors the morning report's
# follow-up staleness rule.
STALE_DAYS = 14

# Session statuses where a skill's outcome is DETERMINABLE at all (so a
# success-rate is computable) — the full terminal set, not just failures.
# 'active'/'checkpointed'/'expired' are not terminal-for-outcome. NB:
# ``learning/skills/effectiveness.py`` uses ``status == 'failed'`` as its
# *failure* signal; here we use both terminals to mean "outcome is knowable".
_TERMINAL_SESSION_STATUS = ("completed", "failed")


async def _scalar(db: aiosqlite.Connection, sql: str, params: tuple = ()) -> int:
    cur = await db.execute(sql, params)
    row = await cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


async def _group_counts(db: aiosqlite.Connection, sql: str) -> dict[str, int]:
    cur = await db.execute(sql)
    return {(r[0] or "∅"): r[1] for r in await cur.fetchall()}


def _loop_label(total: int, *, flowing: int, leaked: int) -> str:
    """Data-derived loop status (never hardcoded):

    EMPTY   — nothing captured yet
    OPEN    — captured but nothing is flowing through (acted on / measured)
    PARTIAL — some flows, some leaks
    CLOSED  — everything captured has flowed through, no leak
    """
    if total == 0:
        return "EMPTY"
    if flowing == 0:
        return "OPEN"
    return "PARTIAL" if leaked > 0 else "CLOSED"


async def procedure_funnel(db: aiosqlite.Connection) -> dict:
    """Procedures are outcome-graded. ``procedural_memory`` now carries TWO
    distinct usage counters:

    - ``surfaced_count`` — a contextual hook put the procedure into a model's
      context (the proactive memory hook on a prompt, or the PreToolUse advisor
      on a tool call). Passive exposure. NOT read by the promoter.
    - ``invocation_count`` — the procedure was explicitly recalled/fired via the
      ``procedure_recall`` MCP tool. Active actuation; the promoter's read-signal.

    So the honest funnel is captured → **surfaced → invoked** → measured. A
    procedure that has been neither surfaced nor invoked has never reached a
    model at all — that is the real leak (golden-dormant that never gets to
    mature). ``reached`` (surfaced OR invoked) is the loop's "flowing" signal."""
    total = await _scalar(db, "SELECT COUNT(*) FROM procedural_memory")
    surfaced = await _scalar(
        db, "SELECT COUNT(*) FROM procedural_memory WHERE surfaced_count > 0"
    )
    invoked = await _scalar(
        db, "SELECT COUNT(*) FROM procedural_memory WHERE invocation_count > 0"
    )
    reached = await _scalar(
        db,
        "SELECT COUNT(*) FROM procedural_memory "
        "WHERE surfaced_count > 0 OR invocation_count > 0",
    )
    measured = await _scalar(
        db,
        "SELECT COUNT(*) FROM procedural_memory WHERE success_count + failure_count > 0",
    )
    deprecated = await _scalar(
        db, "SELECT COUNT(*) FROM procedural_memory WHERE deprecated = 1"
    )
    by_tier = await _group_counts(
        db, "SELECT activation_tier, COUNT(*) FROM procedural_memory GROUP BY activation_tier"
    )
    leak_never_reached = total - reached
    return {
        "artifact": "procedure",
        "captured": total,
        # NOTE: surfaced and invoked OVERLAP (a procedure can be both). Do not
        # sum them — use ``reached`` (the de-duped union) for total reach.
        "surfaced": surfaced,   # surfaced_count > 0 (contextual hooks)
        "invoked": invoked,     # invocation_count > 0 (explicit procedure_recall)
        "reached": reached,     # surfaced OR invoked, de-duped — the flow signal
        "measured": measured,
        "by_tier": by_tier,
        "deprecated": deprecated,
        "leak_never_reached": leak_never_reached,
        "loop": _loop_label(total, flowing=reached, leaked=leak_never_reached),
    }


async def skill_funnel(db: aiosqlite.Connection) -> dict:
    """Skills are file-based (``SKILL.md``) and — by deliberate design — **NOT
    outcome-graded**: there is no skill equivalent of the procedure promoter
    (skills have no per-invocation execution outcome). This funnel therefore
    reports the HONEST state of the skill feedback signal rather than a fake
    "closed" one. It is the LC2-honest observability slice; it writes nothing.

    - ``captured``      — every skill in the library (``list_available_skills``).
    - ``instrumented``  — library skills appearing in ≥1 ``cc_sessions.skill_tags``.
      That tag is set today only for background sessions (task + reflection);
      foreground sessions (the bulk of usage) tag nothing, so most skills are
      uninstrumented.
    - ``measured``      — instrumented skills with ≥1 **terminal-status**
      (completed/failed) session, so a success-rate is computable. A skill used
      only in *successful* sessions IS measured (rate = 1.0) — ``measured`` means
      "outcome is knowable", NOT "has a failure".
    - ``leak_uninstrumented`` — ``captured − instrumented``: skills with no usage
      signal at all. This is the real, large leak — the missing afferent nerve
      (foreground usage capture + a graded outcome source). Closing it is the
      separately-documented **LC2-maturity** build, not this read-only slice.

    Tags are matched by exact membership against the library, so a non-skill tag
    (e.g. a reflection pseudo-label like ``strategic-reflection``, or a ``profile``
    value like ``research`` that happens to collide with a skill name) does not
    inflate ``instrumented`` unless it is genuinely a library skill in the list.
    """
    from genesis.learning.skills import wiring

    # list_available_skills() is synchronous filesystem I/O (iterdir over 2 dirs).
    # Acceptable on the loop here: the library is small (~30 entries), paths are
    # local, and this tool is operator-invoked (no hot path). Would need
    # run_in_executor only if the skills dir moved to slow/network storage.
    library = set(wiring.list_available_skills())
    captured = len(library)

    # Unlike the sibling funnels (pure SQL-side COUNT via ``_scalar``), skill
    # usage lives inside the ``metadata`` JSON blob, so we fetch the matching
    # rows and intersect in Python. The ``LIKE`` bounds this to rows that carry
    # skill_tags (background sessions only today) — a small set; no metadata
    # index exists, but the scan stays cheap at this scale.
    cur = await db.execute(
        "SELECT metadata, status FROM cc_sessions WHERE metadata LIKE '%skill_tags%'"
    )
    instrumented: set[str] = set()
    measured: set[str] = set()
    for raw, status in await cur.fetchall():
        if not raw:
            continue
        try:
            tags = json.loads(raw).get("skill_tags", [])
        except (json.JSONDecodeError, TypeError, AttributeError):
            continue
        if not isinstance(tags, list):
            continue
        hit = library.intersection(tags)
        if not hit:
            continue
        instrumented |= hit
        if status in _TERMINAL_SESSION_STATUS:
            measured |= hit

    leak_uninstrumented = captured - len(instrumented)
    return {
        "artifact": "skill",
        "captured": captured,
        "instrumented": len(instrumented),
        "measured": len(measured),
        "graded": False,  # skills are NOT outcome-graded (file-based, by design)
        "leak_uninstrumented": leak_uninstrumented,
        "loop": _loop_label(
            captured, flowing=len(instrumented), leaked=leak_uninstrumented
        ),
        "note": (
            "skills are file-based and NOT outcome-graded; instrumented = appears "
            "in a session's skill_tags (only background sessions tag today), "
            "measured = outcome computable (terminal-status session). "
            "leak_uninstrumented = no usage signal at all (foreground usage "
            "uncaptured + no graded outcome source) — closing it is LC2-maturity. "
            "Foreground and dispatched skill usage: see the skill_usage_status tool."
        ),
    }


async def observation_funnel(db: aiosqlite.Connection, *, stale_before: str) -> dict:
    """Observations: actuation signal = ``influenced_action``. Leak = unresolved,
    un-actuated, and aged out."""
    total = await _scalar(db, "SELECT COUNT(*) FROM observations")
    surfaced = await _scalar(
        db, "SELECT COUNT(*) FROM observations WHERE surfaced_count > 0"
    )
    actuated = await _scalar(
        db, "SELECT COUNT(*) FROM observations WHERE influenced_action = 1"
    )
    resolved = await _scalar(db, "SELECT COUNT(*) FROM observations WHERE resolved = 1")
    leak_stale = await _scalar(
        db,
        "SELECT COUNT(*) FROM observations "
        "WHERE resolved = 0 AND influenced_action = 0 AND created_at < ?",
        (stale_before,),
    )
    return {
        "artifact": "observation",
        "captured": total,
        "surfaced": surfaced,
        "actuated": actuated,
        "resolved": resolved,
        "leak_stale_unactuated": leak_stale,
        "loop": _loop_label(total, flowing=actuated, leaked=leak_stale),
    }


# Reflection-OUTPUT observation types — the actuation-bearing reflection
# artifacts. EXPLICIT allow-list, deliberately NOT a ``LIKE '%reflection%'``:
# that would wrongly pull in ``quarantined_reflection`` (gatekept failures, not
# actuation). ``learning`` is excluded too — it is shared with the learning
# pipeline (``learning/pipeline.py``), so it isn't reflection-exclusive.
_REFLECTION_OBS_TYPES = (
    "light_reflection",
    "micro_reflection",
    "reflection_output",
    "reflection_summary",
    "reflection_observation",
)


async def reflection_funnel(db: aiosqlite.Connection) -> dict:
    """Reflections actuate as OBSERVATIONS, not via ``reflection_corpus``.

    ``reflection_corpus`` is the raw reflection-LLM transcript log; its
    ``used_in_optimization`` column was reserved for a prompt-optimization
    pipeline that was never built (zero writers in the codebase) — so a 0 there
    is NOT a leak, it's an unbuilt arc. The real actuation flows through the
    reflection-output observations (``_REFLECTION_OBS_TYPES``), measured by
    ``influenced_action``.

    This is a focused SUBSET view of rows already counted in
    ``observation_funnel`` (they live in both), so it intentionally emits **no**
    ``leak_`` key — the staleness/leak of those rows is owned by
    ``observation_funnel`` and must not be double-counted in the umbrella's
    open-seams. ``leaked`` here is internal to the loop label only.
    """
    placeholders = ",".join("?" for _ in _REFLECTION_OBS_TYPES)
    captured = await _scalar(
        db,
        f"SELECT COUNT(*) FROM observations WHERE type IN ({placeholders})",
        _REFLECTION_OBS_TYPES,
    )
    actuated = await _scalar(
        db,
        f"SELECT COUNT(*) FROM observations "
        f"WHERE type IN ({placeholders}) AND influenced_action = 1",
        _REFLECTION_OBS_TYPES,
    )
    # Raw transcript capture log — context only, NOT the actuation signal.
    corpus_captured = await _scalar(db, "SELECT COUNT(*) FROM reflection_corpus")
    corpus_parsed = await _scalar(
        db, "SELECT COUNT(*) FROM reflection_corpus WHERE parsed_ok = 1"
    )
    leaked = captured - actuated  # loop-label math only; never exposed as leak_
    return {
        "artifact": "reflection",
        "captured": captured,
        "actuated": actuated,
        "corpus_captured": corpus_captured,
        "corpus_parsed": corpus_parsed,
        "optimization_pipeline": "not_built",
        "loop": _loop_label(captured, flowing=actuated, leaked=leaked),
        "note": (
            "actuation measured via reflection-output observations (subset of "
            "observation_funnel — not additive); reflection_corpus."
            "used_in_optimization is reserved for an unbuilt optimization "
            "pipeline, not a leak"
        ),
    }


async def followup_funnel(db: aiosqlite.Connection, *, stale_before: str) -> dict:
    """Follow-ups: actuated = past the queue (``scheduled``/``in_progress``/
    ``completed``). Leak = ``pending`` past the stale cutoff (the graveyard)."""
    by_status = await _group_counts(
        db, "SELECT status, COUNT(*) FROM follow_ups GROUP BY status"
    )
    total = sum(by_status.values())
    actuated = (
        by_status.get("scheduled", 0)
        + by_status.get("in_progress", 0)
        + by_status.get("completed", 0)
    )
    pending_stale = await _scalar(
        db,
        "SELECT COUNT(*) FROM follow_ups WHERE status = 'pending' AND created_at < ?",
        (stale_before,),
    )
    return {
        "artifact": "follow_up",
        "captured": total,
        "by_status": by_status,
        "actuated": actuated,
        "leak_pending_stale": pending_stale,
        "loop": _loop_label(total, flowing=actuated, leaked=pending_stale),
    }


async def proposal_funnel(db: aiosqlite.Connection, *, stale_before: str) -> dict:
    """Ego proposals: actuated = sanctioned for action (``approved``/``executed``).
    Leak = ``pending`` past the stale cutoff (approval never came)."""
    by_status = await _group_counts(
        db, "SELECT status, COUNT(*) FROM ego_proposals GROUP BY status"
    )
    total = sum(by_status.values())
    actuated = by_status.get("approved", 0) + by_status.get("executed", 0)
    pending_stale = await _scalar(
        db,
        "SELECT COUNT(*) FROM ego_proposals WHERE status = 'pending' AND created_at < ?",
        (stale_before,),
    )
    return {
        "artifact": "ego_proposal",
        "captured": total,
        "by_status": by_status,
        "actuated": actuated,
        "leak_pending_stale": pending_stale,
        "loop": _loop_label(total, flowing=actuated, leaked=pending_stale),
    }


# ── Tool-call misses (#4750) ────────────────────────────────────────────────

# Misses that are not lessons to learn: a non-zero exit is often the expected
# answer (a test that fails, a grep that finds nothing), and a user rejection
# is a decision, not an error, and an interrupted call (the session ended
# before its result was recorded) has no known outcome. Counted, never
# treated as repeats (owner ruling 2026-12-10).
_NOT_REPEATABLE = frozenset({"exit_nonzero", "user_rejected", "denied_interrupted"})
# A reason seen in this many distinct sessions within the lookback is an open
# seam: the same failure keeps coming back.
SEAM_SESSIONS = 3
# Fewer sessions than this in the window and a share is noise, not a trend
# (owner ruling 2026-12-10): the result says so in trend_ready.
TREND_MIN_SESSIONS = 20
# A session's own earlier failure makes a repeat only when it is at least
# this old at the window start, so a retry across the window boundary is
# not one (owner ruling 2026-12-10).
OWN_REPEAT_GAP = timedelta(days=1)
TOP_REASONS = 15
_REASON_CHARS = 160
# Bumped whenever the reason key or the repeat rule changes, so a weekly series
# never silently compares two definitions.
DEFINITION_VERSION = 1
_UNKNOWN = "reason unknown"

# The hook script is the last .py/.sh name in the prefix before "]:" — after
# "hooks/" for the guard launcher, or a bare path for a shell hook.
_HOOK_SCRIPT = re.compile(r"[\w.-]+\.(?:py|sh)\b")
_HOOK_TAIL = re.compile(r"\]:\s*(.*)", re.S)
_PATH = re.compile(r"(?:~|\.{0,2})?/[\w.@%+=:,/-]+")
_HEXID = re.compile(r"\b[0-9a-f]{7,}\b")
_NUMBER = re.compile(r"\b\d[\d,]*\b")
_QUOTED = re.compile(r"'[^'\n]{1,80}'")
_FOLLOWED_BY = re.compile(r"followed by:.*", re.S)
_ABBREVIATION = re.compile(r"\b(e\.g|i\.e|etc)\.", re.I)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s|\n")

# A session meeting its own reason again counts as a repeat when its earlier
# hit is at least OWN_REPEAT_GAP before the window start: sessions here run
# for weeks (owner ruling 2026-12-10).
REASON_DEFINITION = (
    "reason = the hook script plus the first sentence of its first non-NOTE line "
    "for a hook refusal, otherwise the tool plus the first sentence of the stored "
    "snippet; paths, hex ids, numbers and short quoted text are replaced by "
    "<path>, <id>, <n> and '<q>', a command after 'followed by:' by <cmd>, and the "
    f"sentence is kept to {_REASON_CHARS} characters. A miss with no stored "
    "snippet has an unknown reason: counted, never a repeat or a seam. A repeat "
    "is a (session, reason) pair whose reason an earlier, different session "
    "already hit within the lookback, or the same session hit at least a day "
    "before the window; retries inside one session count once. Reasons from "
    "exit_nonzero, user_rejected and denied_interrupted misses are kept apart, "
    "so they never make another class's miss a repeat."
)


def _first_sentence(text: str) -> str:
    text = _FOLLOWED_BY.sub("followed by: <cmd>", text)
    text = _ABBREVIATION.sub(lambda m: m.group(1).replace(".", ""), text)
    head = _SENTENCE_END.split(text.strip(), maxsplit=1)[0].strip()
    head = _PATH.sub("<path>", head)
    head = _QUOTED.sub("'<q>'", head)
    head = _HEXID.sub("<id>", head)
    head = _NUMBER.sub("<n>", head)
    return " ".join(head.split())[:_REASON_CHARS]


def miss_reason(tool: str, error_class: str | None, snippet: str | None) -> str:
    """The reason key a repeat is counted by (see ``REASON_DEFINITION``)."""
    if not snippet:
        return f"{tool}: {_UNKNOWN}"
    if error_class == "hook_block":
        tail = _HOOK_TAIL.search(snippet)
        prefix = snippet[: tail.start()] if tail else snippet
        scripts = _HOOK_SCRIPT.findall(prefix)
        name = scripts[-1] if scripts else "hook"
        if not tail:
            return f"{name}: {_UNKNOWN}"
        # A hook may print advisory NOTE lines before the refusal itself.
        lines = [ln for ln in tail.group(1).splitlines() if ln.strip()]
        body = next((ln for ln in lines if not ln.lstrip().startswith("NOTE:")), "")
        return f"{name}: {_first_sentence(body) if body else _UNKNOWN}"
    return f"{tool}: {_first_sentence(snippet)}"


def _share(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


async def miss_funnel(
    db: aiosqlite.Connection, *, since: str, until: str, lookback_days: int = 30
) -> dict:
    """Failed tool calls in ``[since, until)`` and how many repeat a reason
    seen earlier.

    Coverage starts at the transcript writer's first insert (the earliest
    ``recorded_at``), never at the earliest call: a resumed session's first parse
    inserts calls made before the writer existed, and counting those would sample
    only the sessions that happened to resume. Calls before that instant are left
    out of both the window and the history, and ``lookback_complete`` is False
    until a full lookback of history exists. The Stop-hook sensor's Edit/Write
    rows carry no ``recorded_at`` and no class; they are counted as calls, and a
    failed one is ``unclassified``.

    Repeats count (session, reason) pairs, not events, so retries inside one
    session count once and the share does not depend on which session happened
    to hit a failure first. A pair is a repeat when an earlier, different
    session already hit its reason within the lookback, or the same session hit
    it at least ``OWN_REPEAT_GAP`` before the window (a long session that hits
    the same failure again a week later counts; a retry across the window
    start does not). ``exit_nonzero``, ``user_rejected``,
    ``denied_interrupted`` and unknown reasons are counted but never repeats,
    and the first three are keyed apart, so they never make another class's
    miss a repeat. A row whose timestamp Python
    cannot read is skipped. A row with no session id counts as a call and a
    miss but in no session, so it is never a pair, a repeat or a seam's session.
    ``repeat_share`` is repeats over repeatable pairs (None when there are none),
    also split into hook refusals and everything else, since hook refusals are
    most of it and a reworded guard message mints new reasons by itself.
    ``repeat_share_hook_script`` repeats the hook share keyed on the hook script
    alone (unnamed hooks left out), which a rewording cannot move. ``sessions``
    counts the distinct sessions with a call in the window and
    ``share_sessions`` those with a repeatable pair, which the shares rest
    on; ``trend_ready`` is False below ``TREND_MIN_SESSIONS`` share
    sessions: a share over a handful of sessions is not a trend.
    """
    coverage_start = await _scalar_text(
        db, "SELECT MIN(recorded_at) FROM tool_call_outcomes WHERE recorded_at IS NOT NULL"
    )
    base = {
        "artifact": "tool_call",
        "definition_version": DEFINITION_VERSION,
        "coverage_start": coverage_start,
        "reason_definition": REASON_DEFINITION,
        "limits": [
            "covers sessions started in the main checkout only: no builder, "
            "background, worktree-started or subagent calls (#4755)",
            "failures with no error flag count only where the classifier's strong "
            "text rules match",
            "a NULL class on a failed row means unclassified (sensor rows, rows "
            "written before the class was stored)",
            "flagged and text-inferred failures are not told apart",
            "a reworded hook message starts a new reason, which lowers repeats "
            "without any learning: repeat_share_hook_script keys hook refusals on "
            "the script alone, so a drop in repeat_share_hook that it does not "
            "share is a rewording",
            "hook refusals on Edit and Write are written first by the Stop-hook "
            "sensor with no class, so they count as unclassified, not in the hook "
            "share",
            "read the shares against sessions: a few sessions make a noisy share",
            "a session's own repeat needs a hit a day before the window, so a "
            "short window's share is not comparable with a long one's",
            "loop CLOSED means no repeats in the window, not that learning happened",
            "an ended session's last calls are recorded only if a later extraction "
            "cycle reads its transcript",
            "a hook refusal whose '...]:' prefix ends past the 400-character "
            "snippet has an unknown reason",
            "coverage_start lags the deploy by the extraction cadence; calls in "
            "that lag are left out",
            "a guard refusal sent as a JSON permission deny (no script name in "
            "brackets) is classed denied_permission-rule and counts in the other "
            "share, not the hook share",
            "a reason's class in top_reasons is the first one seen; the sensor's "
            "unclassified rows and transcript rows can share one reason; a reason "
            "met by both a repeatable and a non-repeatable class is listed once per "
            "kind, and counted so in distinct_reasons",
        ],
        "verifications": await _verification_totals(db, since=since, until=until),
    }
    if coverage_start is None:
        return {
            **base,
            "sessions": 0,
            "share_sessions": 0,
            "trend_ready": False,
            "calls": 0,
            "misses": 0,
            "loop": "EMPTY",
        }

    since_dt, coverage_dt = _parse_ts(since), _parse_ts(coverage_start)
    if since_dt is None or coverage_dt is None:  # a naive stamp reads as UTC
        raise ValueError(f"unreadable since or coverage start: {since!r}, {coverage_start!r}")
    floor_dt = max(since_dt, coverage_dt).astimezone(UTC)
    floor = floor_dt.isoformat()
    full_history = floor_dt - timedelta(days=lookback_days)
    history_dt = max(full_history, coverage_dt).astimezone(UTC)
    history_from = history_dt.isoformat()
    cur = await db.execute(
        "SELECT session_id, tool_name, success, error_class, error_snippet, timestamp "
        "FROM tool_call_outcomes "
        "WHERE datetime(timestamp) >= datetime(?) AND datetime(timestamp) < datetime(?) "
        "ORDER BY strftime('%Y-%m-%d %H:%M:%f', timestamp), id",
        (history_from, until),
    )
    rows = await cur.fetchall()

    # Every session that hit a key so far, keyed on (repeatable, reason) so an
    # exit_nonzero or user_rejected miss never makes another class's miss with
    # the same text a repeat. Hook refusals are also keyed on the hook script
    # alone: rewording a guard's message cannot move that share, so a drop seen
    # only in the message-level share is a rewording, not learning.
    seen: dict[tuple[bool, str], set[str]] = {}
    seen_scripts: dict[str, set[str]] = {}
    # (session, key) pairs whose own earlier hit is old enough to repeat.
    own_early: set[tuple[str, str]] = set()
    own_early_scripts: set[tuple[str, str]] = set()
    own_cutoff = floor_dt - OWN_REPEAT_GAP
    window_sessions: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    script_pairs: set[tuple[str, str]] = set()
    script_counts = [0, 0]  # [repeatable pairs, repeats]
    calls = misses = unknown = 0
    pair_counts = {"hook": [0, 0], "other": [0, 0]}  # [repeatable pairs, repeats]
    by_class: dict[str, int] = {}
    reasons: dict[tuple[bool, str], dict] = {}
    for session_id, tool, success, error_class, snippet, ts in rows:
        when = _parse_ts(ts)
        if when is None:  # SQLite read it, Python cannot: neither window nor history
            continue
        sid = session_id or ""
        in_window = when >= floor_dt
        if in_window and sid:
            window_sessions.add(sid)
        if success:
            calls += in_window
            continue
        cls = error_class or "unclassified"
        reason = miss_reason(tool or "unknown", error_class, snippet)
        known = not reason.endswith(f": {_UNKNOWN}")
        repeatable_cls = cls not in _NOT_REPEATABLE
        prior = seen.setdefault((repeatable_cls, reason), set()) if known else set()
        script = reason.split(":", 1)[0] if cls == "hook_block" and known else None
        if script == "hook":  # no script name found; unnamed guards must not merge
            script = None
        prior_scripts = seen_scripts.setdefault(script, set()) if script else set()
        if not in_window:
            if known and repeatable_cls and when <= own_cutoff:
                own_early.add((sid, reason))
                if script:
                    own_early_scripts.add((sid, script))
        else:
            calls += 1
            misses += 1
            by_class[cls] = by_class.get(cls, 0) + 1
            entry = reasons.setdefault(
                (repeatable_cls, reason),
                {"reason": reason, "class": cls, "events": 0, "sessions": set()},
            )
            entry["events"] += 1
            if sid:
                entry["sessions"].add(sid)
            if not known:
                unknown += 1
            elif sid and repeatable_cls and (sid, reason) not in pairs:
                pairs.add((sid, reason))
                bucket = pair_counts["hook" if cls == "hook_block" else "other"]
                bucket[0] += 1
                bucket[1] += bool(prior - {sid}) or (sid, reason) in own_early
                if script and (sid, script) not in script_pairs:
                    script_pairs.add((sid, script))
                    script_counts[0] += 1
                    script_counts[1] += (
                        bool(prior_scripts - {sid}) or (sid, script) in own_early_scripts
                    )
        if sid:
            prior.add(sid)
            prior_scripts.add(sid)

    share_sessions = {s for s, _ in pairs}
    repeatable = pair_counts["hook"][0] + pair_counts["other"][0]
    repeats = pair_counts["hook"][1] + pair_counts["other"][1]
    ranked = sorted(
        reasons.values(), key=lambda e: (-len(e["sessions"]), -e["events"], e["reason"])
    )
    top = [{**e, "sessions": len(e["sessions"])} for e in ranked[:TOP_REASONS]]
    seams = [
        {"reason": e["reason"], "sessions": len(e["sessions"]), "events": e["events"]}
        for e in ranked
        if len(e["sessions"]) >= SEAM_SESSIONS
        and e["class"] not in _NOT_REPEATABLE
        and not e["reason"].endswith(f": {_UNKNOWN}")
    ]
    return {
        **base,
        "window": {
            "since": floor,
            "until": until,
            "lookback_days": lookback_days,
            "history_from": history_from,
            "lookback_complete": history_dt <= full_history,
        },
        "sessions": len(window_sessions),
        "share_sessions": len(share_sessions),
        "trend_ready": len(share_sessions) >= TREND_MIN_SESSIONS,
        "calls": calls,
        "misses": misses,
        "miss_rate": _share(misses, calls),
        "by_class": by_class,
        "reason_unknown": unknown,
        "repeatable_pairs": repeatable,
        "repeats": repeats,
        "repeat_share": _share(repeats, repeatable),
        "repeat_share_hook": _share(pair_counts["hook"][1], pair_counts["hook"][0]),
        "repeat_share_other": _share(pair_counts["other"][1], pair_counts["other"][0]),
        "repeat_share_hook_script": _share(script_counts[1], script_counts[0]),
        "distinct_reasons": len(reasons),
        "top_reasons": top,
        "seams": seams,
        "loop": _loop_label(repeatable, flowing=repeatable - repeats, leaked=repeats),
    }


async def _scalar_text(db: aiosqlite.Connection, sql: str, params: tuple = ()) -> str | None:
    cur = await db.execute(sql, params)
    row = await cur.fetchone()
    return row[0] if row and row[0] is not None else None


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _verification_totals(db: aiosqlite.Connection, *, since: str, until: str) -> dict:
    """Post-merge verification of PRs: the other stated-expectation boundary."""
    merged = await _scalar(
        db,
        "SELECT COUNT(*) FROM pr_verifications "
        "WHERE datetime(merged_at) >= datetime(?) AND datetime(merged_at) < datetime(?)",
        (since, until),
    )
    closed = await _group_counts_params(
        db,
        "SELECT verdict, COUNT(*) FROM pr_verifications WHERE status = 'closed' "
        "AND datetime(closed_at) >= datetime(?) AND datetime(closed_at) < datetime(?) "
        "GROUP BY verdict",
        (since, until),
    )
    never_attempted = await _scalar(
        db,
        "SELECT COUNT(*) FROM pr_verifications WHERE status = 'open' AND attempt_count = 0",
    )
    return {
        "merged_in_window": merged,
        "closed_in_window_by_verdict": closed,
        "open_never_attempted": never_attempted,  # all-time gauge
    }


async def _group_counts_params(
    db: aiosqlite.Connection, sql: str, params: tuple
) -> dict[str, int]:
    cur = await db.execute(sql, params)
    return {(r[0] or "∅"): r[1] for r in await cur.fetchall()}
