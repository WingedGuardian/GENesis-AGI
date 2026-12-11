"""miss_funnel (#4750): failed tool calls and how many repeat a known reason."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from genesis.db.crud import loop_closure as lc

NOW = datetime(2026, 12, 20, tzinfo=UTC)
T0 = NOW - timedelta(days=20)  # the writer's first insert
HOOK = (
    "PreToolUse:Bash hook error: [${{CLAUDE_PROJECT_DIR}}/.claude/hooks/genesis-hook "
    "hooks/example_guard.py]: BLOCKED: heredoc at line {n} of /x/{p}.sh is refused. More text."
)


def _iso(dt):
    return dt.isoformat()


async def _row(
    db, *, sid, tool="Bash", ok=False, cls="other", snippet="boom", when, recorded=T0, tid=None
):
    await db.execute(
        "INSERT INTO tool_call_outcomes (session_id, tool_name, success, error_class,"
        " error_snippet, timestamp, recorded_at, tool_use_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            sid,
            tool,
            1 if ok else 0,
            None if ok else cls,
            None if ok else snippet,
            _iso(when),
            _iso(recorded) if recorded else None,
            tid,
        ),
    )
    await db.commit()


async def _funnel(db, days=30):
    return await lc.miss_funnel(
        db, since=_iso(NOW - timedelta(days=days)), until=_iso(NOW), lookback_days=30
    )


@pytest.mark.asyncio
async def test_no_writer_rows_is_empty(db):
    m = await _funnel(db)
    assert m["loop"] == "EMPTY" and m["coverage_start"] is None and m["calls"] == 0
    assert (m["sessions"], m["share_sessions"], m["trend_ready"]) == (0, 0, False)


@pytest.mark.asyncio
async def test_coverage_starts_at_the_first_insert_not_the_earliest_call(db):
    """A resumed session's first parse inserts old calls. They are neither
    counted nor used as history, so a later miss with the same reason in
    another session is not a repeat."""
    await _row(db, sid="old", when=T0 - timedelta(days=5), snippet="same failure.")
    await _row(db, sid="new", when=T0 + timedelta(days=1), snippet="same failure.")
    await _row(db, sid="new", ok=True, when=T0 + timedelta(days=1))
    m = await _funnel(db)
    assert m["coverage_start"] == _iso(T0)
    assert m["window"]["since"] == _iso(T0)
    assert (m["calls"], m["misses"], m["repeats"]) == (2, 1, 0)
    assert m["miss_rate"] == 0.5


@pytest.mark.asyncio
async def test_a_repeat_is_a_session_meeting_a_reason_another_session_had(db):
    day = T0 + timedelta(days=1)
    await _row(db, sid="a", when=day, snippet="disk full on write.")
    await _row(db, sid="a", when=day + timedelta(hours=1), snippet="disk full on write.")
    await _row(db, sid="b", when=day + timedelta(hours=2), snippet="disk full on write.")
    m = await _funnel(db)
    assert (m["misses"], m["repeatable_pairs"], m["repeats"]) == (3, 2, 1)
    assert m["repeat_share"] == 0.5
    (top,) = m["top_reasons"]
    assert (top["events"], top["sessions"]) == (3, 2)
    assert m["seams"] == []  # two sessions is a repeat, not yet an open seam


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["a", "b"])
async def test_the_share_does_not_depend_on_which_session_failed_first(db, first):
    """Session A retries a failure ten times, session B hits it once. Counting
    events would give 1/11 or 10/11 depending on order; pairs give 1/2 both ways."""
    day = T0 + timedelta(days=1)
    order = ["a", "b"] if first == "a" else ["b", "a"]
    for k, sid in enumerate(order):
        for i in range(10 if sid == "a" else 1):
            await _row(
                db,
                sid=sid,
                when=day + timedelta(hours=k * 12, minutes=i),
                snippet="disk full on write.",
            )
    m = await _funnel(db)
    assert (m["repeatable_pairs"], m["repeats"], m["repeat_share"]) == (2, 1, 0.5)


@pytest.mark.asyncio
async def test_exit_codes_and_rejections_are_counted_but_never_repeats(db):
    day = T0 + timedelta(days=1)
    for i, sid in enumerate("abc"):
        await _row(
            db, sid=sid, cls="exit_nonzero", snippet="Exit code 1", when=day + timedelta(hours=i)
        )
        await _row(
            db,
            sid=sid,
            cls="user_rejected",
            snippet="The user said no.",
            when=day + timedelta(hours=i, minutes=5),
        )
    m = await _funnel(db)
    assert m["misses"] == 6 and m["repeatable_pairs"] == 0 and m["repeats"] == 0
    assert m["repeat_share"] is None
    assert m["seams"] == []
    assert m["by_class"] == {"exit_nonzero": 3, "user_rejected": 3}
    assert m["loop"] == "EMPTY"  # nothing repeatable, so nothing closed either


@pytest.mark.asyncio
async def test_hook_reasons_normalise_paths_and_numbers_and_become_a_seam(db):
    day = T0 + timedelta(days=1)
    for i, sid in enumerate("abc"):
        await _row(
            db,
            sid=sid,
            cls="hook_block",
            snippet=HOOK.format(n=i + 3, p=f"f{i}"),
            when=day + timedelta(hours=i),
        )
    m = await _funnel(db)
    (top,) = m["top_reasons"]
    assert top["reason"] == "example_guard.py: BLOCKED: heredoc at line <n> of <path> is refused."
    assert (top["sessions"], m["repeats"]) == (3, 2)
    assert m["seams"] == [{"reason": top["reason"], "sessions": 3, "events": 3}]
    assert m["repeat_share_hook"] == round(2 / 3, 4) and m["repeat_share_other"] is None


@pytest.mark.asyncio
async def test_a_reworded_guard_shows_as_a_script_level_repeat(db):
    """Session A meets a guard's old wording, session B the new wording. The
    message-level share sees two different reasons; the script-level share
    sees the same guard again."""
    day = T0 + timedelta(days=1)
    pfx = "PreToolUse:Bash hook error: [/h/hooks/g.py]: "
    await _row(db, sid="a", cls="hook_block", snippet=pfx + "BLOCKED: old words.", when=day)
    await _row(
        db,
        sid="b",
        cls="hook_block",
        snippet=pfx + "BLOCKED: new words.",
        when=day + timedelta(hours=1),
    )
    # A different guard in a third session is not a repeat of g.py.
    await _row(
        db,
        sid="c",
        cls="hook_block",
        snippet="PreToolUse:Bash hook error: [/h/hooks/other.py]: BLOCKED: x.",
        when=day + timedelta(hours=2),
    )
    # An unnamed hook in two sessions is left out of the script-level share.
    for i, sid in enumerate("de"):
        await _row(
            db,
            sid=sid,
            cls="hook_block",
            snippet="Stop hook error: [x]: BLOCKED: y.",
            when=day + timedelta(hours=3 + i),
        )
    m = await _funnel(db)
    assert m["repeat_share_hook"] == round(1 / 5, 4)  # only the unnamed pair repeats
    assert m["repeat_share_hook_script"] == round(1 / 3, 4)


@pytest.mark.asyncio
async def test_an_unknown_reason_is_counted_but_never_a_repeat_or_a_seam(db):
    """With the scrubber down every snippet is withheld; one shared 'unknown'
    key must not read as the same failure recurring everywhere."""
    day = T0 + timedelta(days=1)
    await _row(db, sid="a", ok=True, when=day)  # the writer has run: coverage exists
    for i, sid in enumerate("abc"):
        await _row(db, sid=sid, snippet=None, when=day + timedelta(hours=i))
    # A Stop-hook sensor row: no class, no recorded_at, real-time timestamp.
    await _row(db, sid="d", tool="Edit", cls=None, snippet=None, when=day, recorded=None)
    m = await _funnel(db)
    assert m["by_class"] == {"other": 3, "unclassified": 1}
    assert (m["reason_unknown"], m["repeatable_pairs"], m["repeats"]) == (4, 0, 0)
    assert m["seams"] == []


@pytest.mark.asyncio
async def test_history_older_than_the_lookback_does_not_make_a_repeat(db):
    early = T0 + timedelta(days=1)
    await _row(db, sid="a", when=early, snippet="flaky network.")
    await _row(db, sid="b", when=early + timedelta(days=40), snippet="flaky network.")
    m = await lc.miss_funnel(
        db,
        since=_iso(early + timedelta(days=35)),
        until=_iso(early + timedelta(days=45)),
        lookback_days=30,
    )
    assert (m["misses"], m["repeats"]) == (1, 0)
    assert m["window"]["lookback_complete"] is True


@pytest.mark.asyncio
async def test_a_long_session_meeting_its_own_reason_again_later_is_a_repeat(db):
    """Sessions here run for weeks: the same session hitting the same failure
    in a later window has not learned, so its pair is a repeat."""
    await _row(db, sid="a", when=T0 + timedelta(days=1), snippet="disk full on write.")
    await _row(db, sid="a", when=NOW - timedelta(days=2), snippet="disk full on write.")
    m = await _funnel(db, days=7)
    assert (m["misses"], m["repeatable_pairs"], m["repeats"]) == (1, 1, 1)
    assert m["repeat_share"] == 1.0


@pytest.mark.asyncio
async def test_an_interrupted_call_is_a_miss_but_never_a_repeat_or_a_seam(db):
    day = T0 + timedelta(days=1)
    for i, sid in enumerate("abc"):
        await _row(
            db,
            sid=sid,
            cls="denied_interrupted",
            snippet="[Tool call interrupted: the session ended first.",
            when=day + timedelta(hours=i),
        )
    m = await _funnel(db)
    assert (m["misses"], m["repeatable_pairs"], m["repeats"]) == (3, 0, 0)
    assert m["seams"] == []


@pytest.mark.asyncio
async def test_repeats_follow_call_time_not_insert_order(db):
    """The extractor writes one session's batch at a time, so an earlier call
    can hold a higher row id. b's hit before the window, written after a's
    hit inside it, still makes a's pair a repeat."""
    start = NOW - timedelta(days=7)
    await _row(db, sid="a", when=start + timedelta(days=2), snippet="disk full on write.")
    await _row(db, sid="b", when=start - timedelta(hours=3), snippet="disk full on write.")
    m = await _funnel(db, days=7)
    assert (m["repeatable_pairs"], m["repeats"]) == (1, 1)


@pytest.mark.asyncio
async def test_a_retry_across_the_window_start_is_not_a_repeat(db):
    """A session's own failure just before the window is the same retry loop,
    not a failure met again later."""
    start = NOW - timedelta(days=7)
    await _row(db, sid="a", when=start - timedelta(seconds=1), snippet="disk full on write.")
    await _row(db, sid="a", when=start + timedelta(seconds=1), snippet="disk full on write.")
    m = await _funnel(db, days=7)
    assert (m["repeatable_pairs"], m["repeats"]) == (1, 0)
    await _row(db, sid="a", when=start - lc.OWN_REPEAT_GAP, snippet="disk full on write.")
    m = await _funnel(db, days=7)
    assert m["repeats"] == 1


@pytest.mark.asyncio
async def test_another_session_just_before_the_window_still_makes_a_repeat(db):
    start = NOW - timedelta(days=7)
    await _row(db, sid="a", when=start - timedelta(hours=3), snippet="disk full on write.")
    await _row(db, sid="b", when=start - timedelta(hours=2), snippet="disk full on write.")
    await _row(db, sid="a", when=start + timedelta(hours=1), snippet="disk full on write.")
    m = await _funnel(db, days=7)
    assert (m["repeatable_pairs"], m["repeats"]) == (1, 1)


@pytest.mark.asyncio
async def test_a_session_hit_just_before_the_window_does_not_hide_a_later_session(db):
    """a met the failure just before the window, b met it inside the window,
    then a met it again: b hit it before a's in-window hit, so both repeat."""
    start = NOW - timedelta(days=7)
    pfx = "PreToolUse:Bash hook error: [/h/hooks/g.py]: "
    for sid, at in (("a", -3), ("b", 1), ("a", 2)):
        await _row(
            db,
            sid=sid,
            cls="hook_block",
            snippet=pfx + "BLOCKED: same words.",
            when=start + timedelta(hours=at),
        )
    m = await _funnel(db, days=7)
    assert (m["repeatable_pairs"], m["repeats"]) == (2, 2)  # each met the other first
    assert m["repeat_share_hook_script"] == 1.0
    await _row(
        db,
        sid="a",
        cls="hook_block",
        snippet=pfx + "BLOCKED: same words.",
        when=start + timedelta(hours=-3, minutes=1),
    )
    m = await _funnel(db, days=7)
    assert m["repeats"] == 2  # a's own extra hit before the window changes nothing


@pytest.mark.asyncio
async def test_the_gap_is_measured_to_the_window_start(db):
    """An own hit less than a day before the window start is not old enough,
    however long before the in-window hit it was."""
    start = NOW - timedelta(days=7)
    await _row(
        db,
        sid="a",
        when=start - lc.OWN_REPEAT_GAP + timedelta(hours=1),
        snippet="disk full on write.",
    )
    await _row(db, sid="a", when=start + timedelta(days=2), snippet="disk full on write.")
    m = await _funnel(db, days=7)
    assert (m["repeatable_pairs"], m["repeats"]) == (1, 0)


@pytest.mark.asyncio
async def test_a_row_python_cannot_read_is_skipped_and_an_empty_session_is_no_session(db):
    start = NOW - timedelta(days=7)
    await db.execute(
        "INSERT INTO tool_call_outcomes (session_id, tool_name, success, error_class,"
        " error_snippet, timestamp, recorded_at) VALUES ('b', 'Bash', 0, 'other',"
        " 'disk full on write.', ?, ?)",
        ("2461389.5", _iso(T0)),
    )
    await db.commit()
    await _row(db, sid="a", when=start + timedelta(days=2), snippet="disk full on write.")
    await _row(db, sid=None, ok=True, when=start + timedelta(days=2))
    m = await _funnel(db, days=7)
    assert (m["repeatable_pairs"], m["repeats"]) == (1, 0)
    assert (m["sessions"], m["share_sessions"]) == (1, 1)


@pytest.mark.asyncio
async def test_a_failed_row_with_no_session_is_never_a_pair_or_a_seam_session(db):
    day = T0 + timedelta(days=1)
    await _row(db, sid=None, when=day, snippet="disk full on write.")
    for i, sid in enumerate("ab"):
        await _row(db, sid=sid, when=day + timedelta(hours=1 + i), snippet="disk full on write.")
    m = await _funnel(db)
    assert (m["misses"], m["repeatable_pairs"], m["repeats"]) == (3, 2, 1)
    assert m["top_reasons"][0]["sessions"] == 2


@pytest.mark.asyncio
async def test_a_non_repeatable_class_never_joins_a_seam_of_the_same_text(db):
    day = T0 + timedelta(days=1)
    # The repeatable class comes first, so a merged key would carry its class.
    for i, sid in enumerate("de"):
        await _row(
            db, sid=sid, cls="other", snippet="same text here.", when=day + timedelta(hours=i)
        )
    for i, sid in enumerate("abc"):
        await _row(
            db,
            sid=sid,
            cls="exit_nonzero",
            snippet="same text here.",
            when=day + timedelta(hours=5 + i),
        )
    m = await _funnel(db)
    assert m["seams"] == []


@pytest.mark.asyncio
async def test_a_non_repeatable_class_seen_first_never_hides_a_seam(db):
    day = T0 + timedelta(days=1)
    for i, sid in enumerate("xyz"):
        await _row(
            db,
            sid=sid,
            cls="exit_nonzero",
            snippet="same text here.",
            when=day + timedelta(hours=i),
        )
    for i, sid in enumerate("abc"):
        await _row(
            db, sid=sid, cls="other", snippet="same text here.", when=day + timedelta(hours=5 + i)
        )
    m = await _funnel(db)
    assert len(m["seams"]) == 1 and m["seams"][0]["sessions"] == 3


@pytest.mark.asyncio
async def test_a_coverage_start_at_another_offset_bounds_the_lookback_as_a_time(db):
    """Coverage stored at -07:00, a day before the window: the history starts
    there, reported in UTC, and the lookback is incomplete."""
    start = NOW - timedelta(days=7)
    cover = (start - timedelta(days=1)).astimezone(timezone(timedelta(hours=-7)))
    await _row(db, sid="a", when=NOW - timedelta(days=2), snippet="boom.", recorded=cover)
    m = await _funnel(db, days=7)
    assert m["window"]["history_from"] == _iso(start - timedelta(days=1))
    assert m["window"]["lookback_complete"] is False


@pytest.mark.asyncio
async def test_a_since_with_another_offset_is_compared_as_a_time(db):
    """A since at +05:00 is read as a time and reported in UTC."""
    await _row(db, sid="a", when=NOW - timedelta(days=2), snippet="boom.")
    m = await lc.miss_funnel(
        db,
        since=(NOW - timedelta(days=7)).astimezone(timezone(timedelta(hours=5))).isoformat(),
        until=_iso(NOW),
        lookback_days=30,
    )
    assert m["misses"] == 1 and m["window"]["since"] == _iso(NOW - timedelta(days=7))


@pytest.mark.asyncio
async def test_coverage_starting_after_an_offset_since_sets_the_floor(db):
    """Coverage starts two hours after since. Written at +05:00, since reads
    later than coverage as text; as a time it is earlier, so coverage is the floor."""
    start = NOW - timedelta(days=7)
    cover = start + timedelta(hours=2)
    await _row(db, sid="a", when=start + timedelta(hours=1), snippet="boom.", recorded=cover)
    await _row(db, sid="b", when=start + timedelta(hours=3), snippet="boom.", recorded=cover)
    m = await lc.miss_funnel(
        db,
        since=start.astimezone(timezone(timedelta(hours=5))).isoformat(),
        until=_iso(NOW),
        lookback_days=30,
    )
    assert m["misses"] == 1 and m["window"]["since"] == _iso(cover)


@pytest.mark.asyncio
async def test_a_naive_since_reads_as_utc(db):
    await _row(db, sid="a", when=NOW - timedelta(days=2), snippet="boom.")
    m = await lc.miss_funnel(
        db,
        since=(NOW - timedelta(days=7)).replace(tzinfo=None).isoformat(),
        until=_iso(NOW),
        lookback_days=30,
    )
    assert m["misses"] == 1


@pytest.mark.asyncio
async def test_retries_inside_the_window_still_count_once(db):
    """The new rule reaches back before the window only: a session failing
    twice inside the window, with no earlier history, is not a repeat."""
    day = NOW - timedelta(days=3)
    await _row(db, sid="a", when=day, snippet="disk full on write.")
    await _row(db, sid="a", when=day + timedelta(hours=1), snippet="disk full on write.")
    m = await _funnel(db, days=7)
    assert (m["misses"], m["repeatable_pairs"], m["repeats"]) == (2, 1, 0)


@pytest.mark.asyncio
async def test_a_non_repeatable_miss_never_makes_a_repeat_of_the_same_text(db):
    day = T0 + timedelta(days=1)
    await _row(db, sid="a", cls="exit_nonzero", snippet="same text here.", when=day)
    await _row(db, sid="b", cls="other", snippet="same text here.", when=day + timedelta(hours=1))
    m = await _funnel(db)
    assert (m["repeatable_pairs"], m["repeats"]) == (1, 0)


@pytest.mark.asyncio
async def test_a_sensor_timestamp_with_z_and_milliseconds_is_read(db):
    """The Stop-hook sensor writes '...123Z' stamps; they land in the window."""
    when = (NOW - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.123Z")
    await db.execute(
        "INSERT INTO tool_call_outcomes (session_id, tool_name, success, timestamp,"
        " recorded_at) VALUES ('s', 'Edit', 1, ?, ?)",
        (when, _iso(T0)),
    )
    await db.commit()
    m = await _funnel(db, days=7)
    assert m["calls"] == 1 and m["sessions"] == 1


@pytest.mark.asyncio
async def test_a_guard_met_before_the_window_makes_its_reworded_block_a_script_repeat(db):
    """The script-keyed share reaches back before the window too: the guard is
    the same, only its wording changed."""
    pfx = "PreToolUse:Bash hook error: [/h/hooks/g.py]: "
    await _row(
        db,
        sid="a",
        cls="hook_block",
        snippet=pfx + "BLOCKED: old words.",
        when=T0 + timedelta(days=1),
    )
    await _row(
        db,
        sid="b",
        cls="hook_block",
        snippet=pfx + "BLOCKED: new words.",
        when=NOW - timedelta(days=2),
    )
    m = await _funnel(db, days=7)
    assert m["repeat_share_hook"] == 0.0
    assert m["repeat_share_hook_script"] == 1.0


@pytest.mark.asyncio
async def test_a_session_meeting_its_own_guard_again_later_is_a_script_repeat(db):
    pfx = "PreToolUse:Bash hook error: [/h/hooks/g.py]: "
    await _row(
        db,
        sid="a",
        cls="hook_block",
        snippet=pfx + "BLOCKED: old words.",
        when=T0 + timedelta(days=1),
    )
    await _row(
        db,
        sid="a",
        cls="hook_block",
        snippet=pfx + "BLOCKED: new words.",
        when=NOW - timedelta(days=2),
    )
    m = await _funnel(db, days=7)
    assert m["repeat_share_hook_script"] == 1.0


@pytest.mark.asyncio
async def test_another_session_meeting_the_guard_just_before_the_window_is_a_script_repeat(db):
    """Session a met the guard first, but less than a day before the window;
    session b met it after a did, still before the window."""
    start = NOW - timedelta(days=7)
    pfx = "PreToolUse:Bash hook error: [/h/hooks/g.py]: "
    await _row(
        db,
        sid="a",
        cls="hook_block",
        snippet=pfx + "BLOCKED: old words.",
        when=start - timedelta(hours=3),
    )
    await _row(
        db,
        sid="b",
        cls="hook_block",
        snippet=pfx + "BLOCKED: old words.",
        when=start - timedelta(hours=2),
    )
    await _row(
        db,
        sid="a",
        cls="hook_block",
        snippet=pfx + "BLOCKED: new words.",
        when=start + timedelta(hours=1),
    )
    m = await _funnel(db, days=7)
    assert m["repeat_share_hook_script"] == 1.0


@pytest.mark.asyncio
async def test_a_non_repeatable_miss_before_the_window_makes_no_repeat(db):
    await _row(
        db, sid="a", cls="exit_nonzero", snippet="same text here.", when=T0 + timedelta(days=1)
    )
    await _row(db, sid="b", cls="other", snippet="same text here.", when=NOW - timedelta(days=2))
    m = await _funnel(db, days=7)
    assert (m["repeatable_pairs"], m["repeats"]) == (1, 0)


@pytest.mark.asyncio
async def test_sessions_counts_the_sessions_the_shares_rest_on(db):
    day = NOW - timedelta(days=3)
    await _row(db, sid="a", ok=True, when=day)
    await _row(db, sid="b", when=day, snippet="boom.")
    await _row(db, sid="old", ok=True, when=T0 + timedelta(days=1))
    m = await _funnel(db, days=7)
    assert (m["sessions"], m["share_sessions"], m["trend_ready"]) == (2, 1, False)


@pytest.mark.asyncio
async def test_a_share_is_trend_ready_from_the_minimum_session_count(db):
    day = NOW - timedelta(days=3)
    for i in range(lc.TREND_MIN_SESSIONS - 1):
        await _row(db, sid=f"s{i}", snippet="boom.", when=day + timedelta(minutes=i))
    await _row(db, sid="clean", ok=True, when=day)
    m = await _funnel(db, days=7)
    # Twenty sessions with calls, nineteen behind the share: not yet a trend.
    assert (m["sessions"], m["trend_ready"]) == (lc.TREND_MIN_SESSIONS, False)
    await _row(db, sid="last", snippet="boom.", when=day + timedelta(hours=2))
    m = await _funnel(db, days=7)
    assert m["share_sessions"] == lc.TREND_MIN_SESSIONS and m["trend_ready"] is True


@pytest.mark.asyncio
async def test_lookback_is_incomplete_until_a_full_lookback_follows_coverage(db):
    await _row(db, sid="a", ok=True, when=T0 + timedelta(days=1))
    m = await _funnel(db)  # history is clamped to T0, 20 days back
    assert m["window"]["history_from"] == _iso(T0)
    assert m["window"]["lookback_complete"] is False


@pytest.mark.asyncio
async def test_verification_totals_use_the_callers_window_not_the_coverage_floor(db):
    rows = [
        ("v1", T0 + timedelta(days=1), "closed", "pass", T0 + timedelta(days=2), 1),
        ("v2", T0 + timedelta(days=1), "open", None, None, 0),
        ("v3", T0 - timedelta(days=60), "open", None, None, 0),
        ("v4", T0 - timedelta(days=5), "open", None, None, 2),  # before coverage, in window
    ]
    for n, (vid, merged, status, verdict, closed, attempts) in enumerate(rows, 1):
        await db.execute(
            "INSERT INTO pr_verifications (id, repo, pr_number, merged_at, status, verdict,"
            " closed_at, attempt_count, created_at) VALUES (?, 'r', ?, ?, ?, ?, ?, ?, ?)",
            (
                vid,
                n,
                _iso(merged),
                status,
                verdict,
                _iso(closed) if closed else None,
                attempts,
                _iso(merged),
            ),
        )
    await db.commit()
    await _row(db, sid="a", ok=True, when=T0 + timedelta(days=1))
    v = (await _funnel(db))["verifications"]
    assert v == {
        "merged_in_window": 3,
        "closed_in_window_by_verdict": {"pass": 1},
        "open_never_attempted": 2,
    }


def test_miss_reason_keys():
    assert lc.miss_reason("Read", None, None) == "Read: reason unknown"
    assert lc.miss_reason("Bash", "other", "Error at /a/b.py line 12\nnext") == (
        "Bash: Error at <path> line <n>"
    )
    assert lc.miss_reason("Bash", "hook_block", "no script prefix here") == ("hook: reason unknown")
    launcher = (
        "PreToolUse:Bash hook error: [${CLAUDE_PROJECT_DIR}/.claude/hooks/genesis-hook "
        "review_enforcement_commit.py]: BLOCKED: no review."
    )
    shell = "PreToolUse:Bash hook error: [bash /x/scripts/bash_safety_hook.sh]: BLOCKED: rm."
    assert lc.miss_reason("Bash", "hook_block", launcher) == (
        "review_enforcement_commit.py: BLOCKED: no review."
    )
    assert lc.miss_reason("Bash", "hook_block", shell) == "bash_safety_hook.sh: BLOCKED: rm."
    # A launcher that runs another script: the last name is the hook itself.
    plugin = "Stop hook error: [bash /p/hooks/run.py skills/x/measure.py]: failed to measure."
    assert lc.miss_reason("Bash", "hook_block", plugin) == "measure.py: failed to measure."


def test_reason_keys_merge_what_a_person_would_call_one_failure():
    pfx = "PreToolUse:Bash hook error: [/h/hooks/g.py]: "
    # Advisory NOTE lines before the refusal do not become the key.
    noted = pfx + "NOTE: PR #2806 obligation declared.\nBLOCKED: required check missing."
    assert lc.miss_reason("Bash", "hook_block", noted) == "g.py: BLOCKED: required check missing."
    # The command after "followed by:" and short quoted text are not part of the key.
    a = pfx + "Blocked: sleep 30 followed by: tail -5 /x.log echo 'not ready'."
    b = pfx + "Blocked: sleep 9 followed by: gh pr checks 12."
    assert lc.miss_reason("Bash", "hook_block", a) == lc.miss_reason("Bash", "hook_block", b)
    c = pfx + "BLOCKED: first push of 'feat/x' to the public repo."
    d = pfx + "BLOCKED: first push of 'fix/y-z' to the public repo."
    assert lc.miss_reason("Bash", "hook_block", c) == lc.miss_reason("Bash", "hook_block", d)
    # "e.g." does not end the sentence, and thousands separators are one number.
    e = lc.miss_reason("Bash", "other", "cannot parse (e.g. an unbalanced quote) safely. More.")
    assert e == "Bash: cannot parse (eg an unbalanced quote) safely."
    assert lc.miss_reason("Bash", "other", "result of 12,345 tokens.") == (
        "Bash: result of <n> tokens."
    )


@pytest.mark.asyncio
async def test_the_weekly_dimension_reports_numerators_and_denominators(db):
    from genesis.eval.j9_aggregator import _compute_misses

    day = T0 + timedelta(days=1)
    await _row(db, sid="a", when=day, snippet="disk full on write.")
    await _row(db, sid="b", when=day + timedelta(hours=1), snippet="disk full on write.")
    await _row(db, sid="b", ok=True, when=day + timedelta(hours=2))
    metrics, samples = await _compute_misses(
        db, _iso(day - timedelta(days=1)), _iso(day + timedelta(days=6))
    )
    assert samples == 3
    assert (metrics["calls"], metrics["misses"], metrics["miss_rate"]) == (3, 2, round(2 / 3, 4))
    assert (metrics["repeatable_pairs"], metrics["repeats"], metrics["repeat_share"]) == (
        2,
        1,
        0.5,
    )
    assert metrics["definition_version"] == lc.DEFINITION_VERSION
    assert metrics["lookback_complete"] is False
    assert (metrics["sessions"], metrics["share_sessions"]) == (2, 2)
    assert metrics["trend_ready"] is False


@pytest.mark.asyncio
async def test_the_status_tool_carries_the_miss_block_and_its_seams(db, monkeypatch):
    import genesis.mcp.health_mcp as health_mcp_mod
    from genesis.mcp.health import loop_closure_status as tool
    from genesis.mcp.health import self_improvement_status as sis

    now = datetime.now(UTC)
    for i, sid in enumerate("abc"):
        await _row(
            db,
            sid=sid,
            cls="hook_block",
            snippet=HOOK.format(n=1, p="f"),
            when=now - timedelta(hours=i + 1),
            recorded=now - timedelta(days=2),
        )

    class _Svc:
        _db = db

    monkeypatch.setattr(health_mcp_mod, "_service", _Svc())

    async def _bus():
        return {}

    monkeypatch.setattr(sis, "_impl_self_improvement_status", _bus)
    out = await tool._impl_loop_closure_status()
    assert out["misses"]["misses"] == 3 and out["misses"]["repeats"] == 2
    assert any(
        s.startswith("tool_call: 'example_guard.py") and "in 3 sessions" in s
        for s in out["open_seams"]
    )


@pytest.mark.asyncio
async def test_a_failing_miss_block_never_fails_the_status_tool(db, monkeypatch):
    import genesis.mcp.health_mcp as health_mcp_mod
    from genesis.mcp.health import loop_closure_status as tool
    from genesis.mcp.health import self_improvement_status as sis

    class _Svc:
        _db = db

    async def _boom(*_a, **_k):
        raise RuntimeError("no such column: recorded_at")

    async def _bus():
        return {}

    monkeypatch.setattr(health_mcp_mod, "_service", _Svc())
    monkeypatch.setattr(sis, "_impl_self_improvement_status", _bus)
    monkeypatch.setattr(lc, "miss_funnel", _boom)
    out = await tool._impl_loop_closure_status()
    assert out["status"] == "ok"
    assert out["misses"]["status"] == "unavailable"


@pytest.mark.asyncio
async def test_open_seams_are_capped(db, monkeypatch):
    import genesis.mcp.health_mcp as health_mcp_mod
    from genesis.mcp.health import loop_closure_status as tool
    from genesis.mcp.health import self_improvement_status as sis

    class _Svc:
        _db = db

    async def _many(*_a, **_k):
        seams = [{"reason": f"r{i}", "sessions": 3, "events": 3} for i in range(lc.TOP_REASONS + 4)]
        return {"seams": seams}

    async def _bus():
        return {}

    monkeypatch.setattr(health_mcp_mod, "_service", _Svc())
    monkeypatch.setattr(sis, "_impl_self_improvement_status", _bus)
    monkeypatch.setattr(lc, "miss_funnel", _many)
    out = await tool._impl_loop_closure_status()
    tool_lines = [s for s in out["open_seams"] if s.startswith("tool_call:")]
    assert len(tool_lines) == lc.TOP_REASONS + 1
    assert tool_lines[-1] == "tool_call: +4 more recurring reasons (see misses.seams)"
