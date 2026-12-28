"""The once-per-outage page for call sites whose providers keep failing.

Outcomes come from the router's ``llm.call`` spans (``otel_spans``). A busy call
site is failing when, over the last hour, it made at least three attempted
calls, at least 80% failed, the latest failure is under 15 minutes old and the
earliest at least 45 minutes old. A rarely called site is failing when its
latest attempts within a day are a run of three failures spanning 45 minutes or
more. One page
per outage, a reminder a day while it lasts, and one message once no site has
been failing for the cool-down (24 hours).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from genesis.db.crud import observations
from genesis.outreach.types import OutreachStatus
from genesis.routing import exhaustion_notify as en

T0 = 1_800_000_000.0  # a fixed epoch second; every test drives its own clock
HOUR = 3600


class FakePipeline:
    def __init__(self):
        self.sent = []
        self.kwargs = []

    async def submit_raw(self, text, request, **kwargs):
        self.sent.append((text, request))
        self.kwargs.append(kwargs)
        return type("R", (), {"status": OutreachStatus.DELIVERED})()


@pytest.fixture(autouse=True)
def fresh_state():
    en.reset()
    yield
    en.reset()


async def _span(db, site, at, *, ok, attempts=1, process="server", extra=None):
    """One llm.call span as ``Router.route_call`` writes it."""
    attrs = {"call_site": site}
    if attempts is not None:
        attrs["attempts"] = attempts
    attrs.update(extra or {})
    us = int(at * 1_000_000)
    await db.execute(
        "INSERT INTO otel_spans (span_id, trace_id, name, kind, status, status_message,"
        " start_unix_us, end_unix_us, process, call_site, attributes_json)"
        " VALUES (?, ?, 'llm.call', 'llm', ?, ?, ?, ?, ?, ?, ?)",
        (
            uuid.uuid4().hex,
            uuid.uuid4().hex,
            "ok" if ok else "error",
            None if ok else "All providers exhausted",
            us,
            us + 1000,
            process,
            site if ok else None,  # the router fills the column on success only
            json.dumps(attrs),
        ),
    )
    await db.commit()


async def _fail(db, site, n, at, span=50 * 60, **kw):
    """n exhausted calls spread evenly over ``span`` seconds, the latest at ``at``."""
    step = span / (n - 1) if n > 1 else 0
    for i in range(n):
        await _span(db, site, at - step * i, ok=False, **kw)


async def _ok(db, site, n, at, span=50 * 60):
    """n successful calls spread over ``span``, all before ``at``."""
    step = span / n
    for i in range(n):
        await _span(db, site, at - step * i - 30, ok=True)


async def _exhausted_event(db, site, at, called_failed, skipped):
    """An ``all_exhausted`` event, its message built by the router's own clause."""
    from genesis.routing.router import _exhaustion_clause

    message = (
        f"All providers exhausted for {site} "
        f"({len(called_failed)} attempted of {len(called_failed) + len(skipped)} walkable"
        f"{_exhaustion_clause(list(called_failed), list(skipped))})"
    )
    details = {
        "call_site": site,
        "failed_providers": [*called_failed, *(n for n, _ in skipped)],
    }
    stamp = datetime.fromtimestamp(at, UTC).isoformat()
    await db.execute(
        "INSERT INTO events (id, timestamp, subsystem, severity, event_type, message, details)"
        " VALUES (?, ?, 'routing', 'error', 'all_exhausted', ?, ?)",
        (uuid.uuid4().hex, stamp, message, json.dumps(details)),
    )
    await db.commit()


async def _busy(db, site, at):
    """A busy site mostly failing: four failures over 45 minutes, then a success.
    The busy rule matches (80%); the rare rule does not (the latest attempt worked)."""
    for minutes in (50, 35, 20, 5):
        await _span(db, site, at - minutes * 60, ok=False)
    await _span(db, site, at - 120, ok=True)


async def _out(db, now, *, eligible=None):
    outcomes = await en._site_outcomes(db, now, en._DAY_S)
    return en.out_sites(outcomes, now, eligible=eligible)


async def _open_rows(db, content_hash=en.LIVE_HASH):
    rows = await observations.query(db, source=en.SOURCE, type=en.TYPE, resolved=False, limit=50)
    return [r for r in rows if r.get("content_hash") == content_hash]


async def _surface(db):
    rows = await _open_rows(db) + await _open_rows(db, en.PROPOSED_HASH)
    await observations.mark_surfaced(db, [r["id"] for r in rows], datetime.now(UTC).isoformat())


async def _sweep(db, now, *, mode="live", pipeline=None, eligible=None, spans_enabled=True):
    return await en.sweep(
        db,
        mode=mode,
        pipeline=pipeline or FakePipeline(),
        eligible=eligible,
        now=now,
        spans_enabled=spans_enabled,
    )


# ── who is failing now: the busy rule ───────────────────────────────────────


@pytest.mark.asyncio
async def test_a_busy_site_mostly_failing_for_the_hour_is_out(db):
    await _busy(db, "21_session_observer", T0)
    assert await _out(db, T0) == ["21_session_observer"]


@pytest.mark.asyncio
async def test_fewer_than_three_calls_are_not_out(db):
    await _fail(db, "13_morning_report", 2, T0)
    assert await _out(db, T0) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("fails", "oks", "out"), [(4, 1, True), (3, 1, False)])
async def test_eighty_percent_exhausted_is_the_line(db, fails, oks, out):
    await _fail(db, "x", fails, T0)
    await _ok(db, "x", oks, T0)
    assert (await _out(db, T0) == ["x"]) is out


@pytest.mark.asyncio
async def test_a_latest_failure_older_than_fifteen_minutes_is_not_out(db):
    """Five failures, then a success: the share still reads 83%, but the latest
    failure is 20 minutes old (and the latest attempt worked)."""
    await _fail(db, "x", 5, T0 - 20 * 60, span=35 * 60)
    await _span(db, "x", T0 - 18 * 60, ok=True)
    assert await _out(db, T0) == []


@pytest.mark.asyncio
async def test_calls_older_than_the_window_do_not_count(db):
    """Failures over an hour old, a success, then one failure now: the window
    holds one call (and the last three attempts are not all failures)."""
    await _fail(db, "x", 5, T0 - HOUR - 6 * 60)
    await _span(db, "x", T0 - HOUR - 60, ok=True)
    await _fail(db, "x", 1, T0)
    assert await _out(db, T0) == []


@pytest.mark.asyncio
async def test_failing_for_forty_five_minutes_means_since_the_first_failure(db):
    """Failures 46, 40, 30 and 14 minutes old: failing since 46 minutes ago and
    still failing 14 minutes ago, though the failures themselves span only 32
    minutes. That is out; with the first at 44 minutes it is not. (A success
    after them keeps the rare rule out of it.)"""
    for site, first in (("x", 46), ("y", 44)):
        for minutes in (first, 40, 30, 14):
            await _span(db, site, T0 - minutes * 60, ok=False)
        await _span(db, site, T0 - 10 * 60, ok=True)
    assert await _out(db, T0) == ["x"]


@pytest.mark.asyncio
async def test_an_ineligible_site_is_not_out(db):
    await _busy(db, "x", T0)
    assert await _out(db, T0, eligible=lambda site: site != "x") == []


@pytest.mark.asyncio
async def test_a_burst_shorter_than_most_of_the_hour_does_not_open(db):
    await _fail(db, "hot", 10, T0, span=5 * 60)
    assert await _out(db, T0) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["not_run", "cancelled"])
async def test_a_call_that_was_never_attempted_is_not_a_success(db, kind):
    """3 exhausted + 1 ok span with no attempts: out if it is dropped; if it
    counted, 75% and a success among the last three attempts."""
    await _fail(db, "x", 3, T0)
    extra = {"not_run": True, "reason": "degradation"} if kind == "not_run" else None
    await _span(db, "x", T0 - 600, ok=True, attempts=None, extra=extra)
    assert await _out(db, T0) == ["x"]


@pytest.mark.asyncio
async def test_an_exception_span_is_not_a_failure(db):
    """2 exhausted + 1 error span with no attempts (a raised exception): three
    calls if counted, two (under the minimum) if dropped."""
    await _fail(db, "x", 2, T0)
    await _span(db, "x", T0 - 1500, ok=False, attempts=None)
    assert await _out(db, T0) == []


@pytest.mark.asyncio
async def test_a_span_from_another_process_does_not_count(db):
    await _fail(db, "x", 5, T0, process="bridge")
    assert await _out(db, T0) == []


@pytest.mark.asyncio
async def test_the_rules_can_be_asked_about_a_past_moment(db):
    """The sweep looks back for the last failing moment after a restart: calls
    after the moment asked about are not read, by either rule."""
    await _busy(db, "busy", T0)
    for minutes in (10, 20, 30):
        await _span(db, "busy", T0 + minutes * 60, ok=True)
    for hours in (5, 3, 1.5):
        await _span(db, "rare", T0 - hours * HOUR, ok=False)
    await _span(db, "rare", T0 + 20 * 60, ok=True)
    outcomes = await en._site_outcomes(db, T0 + HOUR, en._DAY_S)
    assert en.out_sites(outcomes, T0 + HOUR) == []
    assert en.out_sites(outcomes, T0) == ["busy", "rare"]


# ── who is failing now: the rarely called site ──────────────────────────────


@pytest.mark.asyncio
async def test_a_rarely_called_site_with_three_straight_failures_opens_alone(db):
    """Three failed calls over the last five hours (owner, 2026-12-28)."""
    for hours in (5, 3, 1.5):
        await _span(db, "rare", T0 - hours * HOUR, ok=False)
    assert await _out(db, T0) == ["rare"]


@pytest.mark.asyncio
async def test_three_straight_failures_must_span_forty_five_minutes(db):
    """Three failures within 40 minutes of each other, five hours ago: not an
    outage, and they do not become one by getting older; a fourth failure does it."""
    for minutes in (300, 280, 260):
        await _span(db, "rare", T0 - minutes * 60, ok=False)
    for minutes in (300, 270, 255):  # exactly 45 minutes from first to last
        await _span(db, "edge", T0 - minutes * 60, ok=False)
    assert await _out(db, T0) == ["edge"]
    assert await _out(db, T0 + 2 * HOUR) == ["edge"]
    await _span(db, "rare", T0 + 2 * HOUR, ok=False)
    assert await _out(db, T0 + 2 * HOUR + 60) == ["edge", "rare"]


@pytest.mark.asyncio
async def test_one_quick_burst_of_failures_is_not_an_outage(db):
    """A batch of three calls failing within seconds, hours ago and never
    retried, is one moment of failure (owner, 2026-12-28). The same site
    failing again an hour later is failing."""
    for seconds in (0, 3, 6):
        await _span(db, "batch", T0 - 3 * HOUR + seconds, ok=False)
    assert await _out(db, T0) == []
    await _span(db, "batch", T0 - 2 * HOUR, ok=False)
    assert await _out(db, T0) == ["batch"]


@pytest.mark.asyncio
async def test_a_success_ends_the_run_of_failures(db):
    """Two of the last three attempts failed, across hours: the run is the
    single failure after the success."""
    for hours, ok in ((5, False), (4, False), (3, True), (2, False)):
        await _span(db, "other", T0 - hours * HOUR, ok=ok)
    assert await _out(db, T0) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("n", [1, 2])
async def test_a_site_attempted_fewer_than_three_times_a_day_never_opens(db, n):
    """A once-a-day job's failed run is not enough evidence (stated as a limit)."""
    for k in range(n):
        await _span(db, "daily", T0 - (12 + k) * HOUR, ok=False)
    assert await _out(db, T0) == []


def test_three_failures_older_than_a_day_do_not_count():
    """The rule reads a day of attempts, whatever longer history it is handed."""
    old = [(T0 - h * HOUR, False, T0 - h * HOUR) for h in (30, 28, 26)]
    assert en.out_sites({"rare": old}, T0) == []
    recent = [(T0 - h * HOUR, False, T0 - h * HOUR) for h in (20, 10, 2)]
    assert en.out_sites({"rare": recent}, T0) == ["rare"]


# ── one page per outage ─────────────────────────────────────────────────────

DAY = 24 * HOUR


@pytest.mark.asyncio
async def test_an_outage_writes_one_critical_row_led_by_its_count(db):
    await _fail(db, "21_session_observer", 5, T0)
    await _fail(db, "entity_adjudication", 4, T0)
    assert await _sweep(db, T0) == "paged"
    rows = await _open_rows(db)
    assert len(rows) == 1
    assert rows[0]["priority"] == "critical"
    assert rows[0]["content"].startswith("2 call sites out")
    assert "21_session_observer" in rows[0]["content"]


@pytest.mark.asyncio
async def test_a_site_joining_writes_no_second_row_and_shows_in_the_text(db):
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0)
    await _fail(db, "b_site", 5, T0 + 300)
    assert await _sweep(db, T0 + 300) == "held"
    rows = await _open_rows(db)
    assert len(rows) == 1
    assert "b_site" in rows[0]["content"]


@pytest.mark.asyncio
async def test_a_rarely_called_site_failing_alone_pages(db):
    for hours in (5, 3, 1.5):
        await _span(db, "4_light_reflection", T0 - hours * HOUR, ok=False)
    assert await _sweep(db, T0) == "paged"
    (row,) = await _open_rows(db)
    assert row["priority"] == "critical" and "4_light_reflection" in row["content"]


@pytest.mark.asyncio
async def test_nothing_out_writes_nothing(db):
    await _fail(db, "a_site", 2, T0)
    pipeline = FakePipeline()
    assert await _sweep(db, T0, pipeline=pipeline) == "idle"
    assert await _open_rows(db) == [] and pipeline.sent == []


@pytest.mark.asyncio
async def test_a_dismissed_row_stays_quiet_while_the_outage_continues(db):
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0)
    (row,) = await _open_rows(db)
    await observations.mark_surfaced(db, [row["id"]], datetime.now(UTC).isoformat())
    await observations.resolve(
        db,
        row["id"],
        resolved_at=datetime.now(UTC).isoformat(),
        resolution_notes="dismissed by the owner",
    )
    await _fail(db, "a_site", 1, T0 + 300)
    assert await _sweep(db, T0 + 300) == "resumed"
    assert await _open_rows(db) == []
    latest = await observations.latest_by_hash(db, source=en.SOURCE, content_hash=en.LIVE_HASH)
    assert latest["id"] == row["id"] and latest["resolved"]  # not reopened, no new row


@pytest.mark.asyncio
async def test_a_reopened_row_gets_the_current_sites(db):
    """A row closed before it paged is reopened by the next confirmation; it
    must carry the sites failing now, since it can page before the next tick."""
    await _fail(db, "old_site", 5, T0)
    await _sweep(db, T0)
    (row,) = await _open_rows(db)
    await observations.resolve(
        db,
        row["id"],
        resolved_at=datetime.now(UTC).isoformat(),
        resolution_notes="closed early",
    )
    await _fail(db, "new_site", 5, T0 + 300)
    assert await _sweep(db, T0 + 300) == "resumed"
    (reopened,) = await _open_rows(db)
    assert reopened["id"] == row["id"] and "new_site" in reopened["content"]


@pytest.mark.asyncio
async def test_a_rarely_called_site_failing_steadily_pages_once(db):
    """Every call exhausted, one call every 25 minutes, swept every 5 minutes
    for six hours: one row, never ended."""
    pipeline = FakePipeline()
    calls = [T0 - HOUR + 25 * 60 * k for k in range(0, 18)]
    written, rows_seen, actions = set(), set(), []
    t = T0
    while t < T0 + 6 * HOUR:
        for c in calls:
            if c <= t and c not in written:
                await _span(db, "rare", c, ok=False)
                written.add(c)
        actions.append(await _sweep(db, t, pipeline=pipeline))
        for r in await _open_rows(db):
            rows_seen.add(r["id"])
        t += 300
    assert len(rows_seen) == 1
    assert set(actions) == {"paged", "held"} and pipeline.sent == []


# ── the cool-down: when the outage is over ──────────────────────────────────


async def _paged_then_working(db, pipeline, *, surfaced=True, mode="live"):
    """An outage that paged at T0; the site works again from T0 + 10 minutes.
    Returns the last sweep time at which the site was still failing."""
    await _fail(db, "a_site", 5, T0)
    assert await _sweep(db, T0, mode=mode, pipeline=pipeline) == "paged"
    if surfaced:
        await _surface(db)
    await _span(db, "a_site", T0 + 600, ok=True)
    assert await _sweep(db, T0 + 900, mode=mode, pipeline=pipeline) == "held"
    assert await _sweep(db, T0 + 1200, mode=mode, pipeline=pipeline) == "cooling"
    return T0 + 900


@pytest.mark.asyncio
async def test_the_outage_is_over_a_day_after_the_last_failing_sweep(db):
    pipeline = FakePipeline()
    last_failing = await _paged_then_working(db, pipeline)
    assert await _sweep(db, last_failing + DAY - 300, pipeline=pipeline) == "cooling"
    assert len(await _open_rows(db)) == 1 and pipeline.sent == []
    assert await _sweep(db, last_failing + DAY, pipeline=pipeline) == "ended"
    assert await _open_rows(db) == []
    ((text, request),) = pipeline.sent
    assert request.signal_type == en.RECOVERED_SIGNAL and request.topic == en.OVER_TOPIC
    assert "no call site has met the failing rule for 24 hours" in text
    assert "recover" not in text and "working" not in text  # only what was observed
    assert pipeline.kwargs == [{"best_effort": False}]  # the pipeline may retry this one
    assert await _sweep(db, last_failing + DAY + 300, pipeline=pipeline) == "idle"
    assert len(pipeline.sent) == 1


@pytest.mark.asyncio
async def test_failing_again_inside_the_cool_down_is_the_same_outage(db):
    """Providers come back for a few hours and fail again: no second page, no
    closing message, the same row."""
    pipeline = FakePipeline()
    await _paged_then_working(db, pipeline)
    (row,) = await _open_rows(db)
    again = T0 + 6 * HOUR
    await _fail(db, "a_site", 5, again)
    assert await _sweep(db, again, pipeline=pipeline) == "held"
    assert [r["id"] for r in await _open_rows(db)] == [row["id"]]
    # a day after the first failures stopped, the outage is not over: the site's
    # last three attempts (the new ones) failed and nothing was tried since
    assert await _sweep(db, T0 + 900 + DAY, pipeline=pipeline) == "held"
    assert pipeline.sent == []


@pytest.mark.asyncio
async def test_a_shed_stretch_keeps_the_outage_open(db):
    """Degradation sheds the site (not-run spans only): its last three attempts
    still failed, so it is still failing, and nothing is sent."""
    pipeline = FakePipeline()
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0, pipeline=pipeline)
    await _surface(db)
    for k in range(1, 25):
        t = T0 + 300 * k
        await _span(db, "a_site", t - 30, ok=True, attempts=None, extra={"not_run": True})
        assert await _sweep(db, t, pipeline=pipeline) == "held"
    assert pipeline.sent == []


@pytest.mark.asyncio
async def test_an_idle_site_that_opened_on_four_of_five_does_not_recover(db):
    """A reviewer's case: the outage opens on F F O F F and traffic stops. No
    rule says the site is failing now, but nothing says it works either: the
    cool-down runs, three hours of sweeps send nothing, and the message a day
    later claims no recovery."""
    pipeline = FakePipeline()
    for minutes, ok in ((50, False), (40, False), (30, True), (20, False), (5, False)):
        await _span(db, "x", T0 - minutes * 60, ok=ok)
    assert await _sweep(db, T0, pipeline=pipeline) == "paged"
    await _surface(db)
    assert await _sweep(db, T0 + 600, pipeline=pipeline) == "held"
    for k in range(3, 37):
        assert await _sweep(db, T0 + 300 * k, pipeline=pipeline) == "cooling"
    assert pipeline.sent == []
    assert await _sweep(db, T0 + 600 + DAY, pipeline=pipeline) == "ended"
    ((text, _),) = pipeline.sent
    assert "recover" not in text


@pytest.mark.asyncio
async def test_a_restart_mid_outage_neither_ends_it_nor_pages_again(db):
    pipeline = FakePipeline()
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0, pipeline=pipeline)
    en.reset()  # the server restarted: in-memory state is gone, spans are not
    for k in range(1, 4):
        assert await _sweep(db, T0 + 300 * k, pipeline=pipeline) == "held"
    assert len(await _open_rows(db)) == 1 and pipeline.sent == []


@pytest.mark.asyncio
async def test_a_restart_inside_the_cool_down_finds_the_last_failing_moment(db):
    """After a restart the sweep has no memory of when a site last failed; it
    finds that moment in the spans, at the tick's own five-minute steps,
    instead of starting the cool-down again, so restarts cannot keep an outage
    open (and a short last failing stretch is not stepped over)."""
    pipeline = FakePipeline()
    last_failing = await _paged_then_working(db, pipeline)
    en.reset()
    # 2 h 5 min: the last failing moment is 22 five-minute steps back, and not
    # on a fifteen-minute grid from here
    assert await _sweep(db, T0 + 2 * HOUR + 300, pipeline=pipeline) == "cooling"
    assert en._last_out_at == pytest.approx(last_failing, abs=1)
    en.reset()
    assert await _sweep(db, last_failing + DAY - HOUR, pipeline=pipeline) == "cooling"
    en.reset()
    assert await _sweep(db, last_failing + DAY + 900, pipeline=pipeline) == "ended"
    assert [req.topic for _, req in pipeline.sent] == [en.OVER_TOPIC]


@pytest.mark.asyncio
async def test_a_restart_after_a_quiet_day_ends_the_outage_at_once(db):
    pipeline = FakePipeline()
    await _paged_then_working(db, pipeline)
    en.reset()
    assert await _sweep(db, T0 + 2 * DAY, pipeline=pipeline) == "ended"


@pytest.mark.asyncio
async def test_an_outage_that_never_paged_ends_silently(db):
    """The row was never surfaced, so a closing message would announce the end
    of something the owner never heard about."""
    pipeline = FakePipeline()
    last_failing = await _paged_then_working(db, pipeline, surfaced=False)
    assert await _sweep(db, last_failing + DAY, pipeline=pipeline) == "ended"
    assert pipeline.sent == []


@pytest.mark.asyncio
async def test_a_dismissed_outage_still_ends_so_the_next_one_pages(db):
    pipeline = FakePipeline()
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0, pipeline=pipeline)
    (row,) = await _open_rows(db)
    await observations.mark_surfaced(db, [row["id"]], datetime.now(UTC).isoformat())
    await observations.resolve(
        db,
        row["id"],
        resolved_at=datetime.now(UTC).isoformat(),
        resolution_notes="dismissed by the owner",
    )
    await _span(db, "a_site", T0 + 600, ok=True)
    assert await _sweep(db, T0 + 1200, pipeline=pipeline) == "cooling"
    assert await _sweep(db, T0 + 1200 + DAY, pipeline=pipeline) == "ended"
    later = T0 + 3 * DAY
    await _fail(db, "a_site", 5, later)
    assert await _sweep(db, later, pipeline=pipeline) == "paged"
    rows = await _open_rows(db)
    assert len(rows) == 1 and rows[0]["id"] != row["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("blind", "expected", "open_rows"), [(True, "cooling", 1), (False, "ended", 0)]
)
async def test_the_cool_down_does_not_run_while_spans_are_off(db, blind, expected, open_rows):
    """Thirty hours after the site worked again the outage is over. If spans
    were off for most of that time nothing was seen, so it is not."""
    await _paged_then_working(db, FakePipeline())
    assert await _sweep(db, T0 + 29 * HOUR, spans_enabled=not blind) == (
        "no-spans" if blind else "ended"
    )
    if blind:
        assert await _sweep(db, T0 + 30 * HOUR) == expected
    assert len(await _open_rows(db)) == open_rows


@pytest.mark.asyncio
async def test_the_cool_down_length_is_a_setting(db):
    pipeline = FakePipeline()
    last_failing = await _paged_then_working(db, pipeline)
    settings = {**en.DEFAULTS, "cooldown_hours": 6}
    at = last_failing + 6 * HOUR
    assert (
        await en.sweep(db, mode="live", pipeline=pipeline, now=at - 300, settings=settings)
        == "cooling"
    )
    assert await en.sweep(db, mode="live", pipeline=pipeline, now=at, settings=settings) == "ended"
    ((text, _),) = pipeline.sent
    assert "for 6 hours" in text


# ── daily reminder ──────────────────────────────────────────────────────────


async def _age_row(db, content_hash=en.LIVE_HASH, hours=25):
    (row,) = await _open_rows(db, content_hash)
    day_old = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    await db.execute("UPDATE observations SET created_at = ? WHERE id = ?", (day_old, row["id"]))
    await db.commit()


@pytest.mark.asyncio
async def test_a_day_old_outage_gets_one_reminder(db):
    pipeline = FakePipeline()
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0, pipeline=pipeline)
    await _age_row(db)
    await _fail(db, "a_site", 1, T0 + 300)
    await _sweep(db, T0 + 300, pipeline=pipeline)
    await _fail(db, "a_site", 1, T0 + 600)
    await _sweep(db, T0 + 600, pipeline=pipeline)
    assert [req.signal_type for _, req in pipeline.sent] == [en.REMINDER_SIGNAL]
    assert pipeline.kwargs == [{"best_effort": True}]  # no second retry queued by the pipeline


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "sent_at"),
    [
        # failed: tried again an hour later, not at the next sweep
        (OutreachStatus.FAILED, [T0 + 300, T0 + 300 + 3600]),
        # suppressed as a duplicate: one already went out, so no retry
        (OutreachStatus.REJECTED, [T0 + 300]),
        # no channel to send on: final for this process, not retried every hour
        (OutreachStatus.IGNORED, [T0 + 300]),
    ],
)
async def test_an_undelivered_reminder_is_retried_hourly(db, first, sent_at):
    class FlakyPipeline(FakePipeline):
        async def submit_raw(self, text, request, **_):
            self.sent.append((text, request))
            status = first if len(self.sent) == 1 else OutreachStatus.DELIVERED
            return type("R", (), {"status": status})()

    pipeline = FlakyPipeline()
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0, pipeline=pipeline)
    await _age_row(db)
    times = []
    for t in (T0 + 300, T0 + 600, T0 + 900, T0 + 300 + 3600, T0 + 600 + 3600):
        await _fail(db, "a_site", 1, t)
        before = len(pipeline.sent)
        await _sweep(db, t, pipeline=pipeline)
        times += [t] * (len(pipeline.sent) - before)
    assert times == sent_at
    assert {req.signal_type for _, req in pipeline.sent} == {en.REMINDER_SIGNAL}


@pytest.mark.asyncio
async def test_the_row_is_refreshed_when_its_text_changes_and_hourly(db, monkeypatch):
    calls = []
    real = observations.refresh_open_expiry

    async def counting(*a, **kw):
        calls.append(kw.get("content"))
        return await real(*a, **kw)

    monkeypatch.setattr(observations, "refresh_open_expiry", counting)
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0)  # paged: the text has no start time yet
    await _sweep(db, T0 + 300)  # held: the text gains its start time
    await _sweep(db, T0 + 600)  # same text, under an hour: no refresh
    await _sweep(db, T0 + 300 + 3601)  # same text, over an hour: refresh
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_the_reminder_is_deduplicated_and_the_recovery_is_not(db):
    """Through the real governance check: a reminder already delivered within
    20 hours is a duplicate; a recovery never is."""
    from genesis.outreach.config import OutreachConfig, QuietHours
    from genesis.outreach.governance import GovernanceGate
    from genesis.outreach.types import OutreachCategory, OutreachRequest

    config = OutreachConfig(
        quiet_hours=QuietHours(start="22:00", end="07:00"),
        channel_preferences={"default": "telegram"},
        thresholds={"blocker": 0.0, "alert": 0.3, "surplus": 0.7, "digest": 0.0},
        max_daily=5,
        surplus_daily=1,
        content_daily=3,
        notification_daily=10,
        morning_report_time="07:00",
        engagement_timeout_hours=24,
        engagement_poll_minutes=60,
    )
    gate = GovernanceGate(config, db)
    now = datetime.now(UTC).isoformat()

    def request(signal, topic):
        return OutreachRequest(
            category=OutreachCategory.BLOCKER,
            topic=topic,
            context="x",
            salience_score=1.0,
            signal_type=signal,
            source_id=f"{signal}:1",
        )

    for signal, topic in (
        (en.REMINDER_SIGNAL, en.REMINDER_TOPIC),
        (en.RECOVERED_SIGNAL, en.OVER_TOPIC),
    ):
        await db.execute(
            "INSERT INTO outreach_history (id, signal_type, topic, category, salience_score,"
            " channel, message_content, created_at, delivered_at)"
            " VALUES (?, ?, ?, 'blocker', 1.0, 'telegram', 'x', ?, ?)",
            (uuid.uuid4().hex, signal, topic, now, now),
        )
    await db.commit()
    assert await gate.is_duplicate(request(en.REMINDER_SIGNAL, en.REMINDER_TOPIC))
    assert not await gate.is_duplicate(request(en.RECOVERED_SIGNAL, en.OVER_TOPIC))


# ── the lever ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_off_ends_an_open_outage_silently(db):
    pipeline = FakePipeline()
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0, pipeline=pipeline)
    await _surface(db)  # paged, so only "off" keeps the recovery message away
    assert await _sweep(db, T0 + 300, mode="off", pipeline=pipeline) == "off-ended"
    assert await _open_rows(db) == [] and pipeline.sent == []


@pytest.mark.asyncio
async def test_off_wins_over_spans_being_off(db):
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0)
    assert await _sweep(db, T0 + 300, mode="off", spans_enabled=False) == "off-ended"


@pytest.mark.asyncio
async def test_propose_only_writes_high_and_sends_nothing(db):
    """Not even when the outage ends, and even after the morning report listed
    the row (surfaced): only live sends the closing message."""
    pipeline = FakePipeline()
    last_failing = await _paged_then_working(db, pipeline, mode="propose_only")
    assert await _open_rows(db) == []
    rows = await _open_rows(db, en.PROPOSED_HASH)
    assert len(rows) == 1 and rows[0]["priority"] == "high"
    at = last_failing + DAY
    assert await _sweep(db, at, mode="propose_only", pipeline=pipeline) == "ended"
    assert pipeline.sent == []


@pytest.mark.asyncio
async def test_propose_only_sends_no_reminder_for_a_day_old_outage(db):
    pipeline = FakePipeline()
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0, mode="propose_only", pipeline=pipeline)
    await _age_row(db, en.PROPOSED_HASH)
    await _fail(db, "a_site", 1, T0 + 300)
    await _sweep(db, T0 + 300, mode="propose_only", pipeline=pipeline)
    assert pipeline.sent == []


@pytest.mark.asyncio
async def test_turning_propose_only_to_live_mid_outage_pages(db):
    await _fail(db, "a_site", 5, T0)
    await _sweep(db, T0, mode="propose_only")
    await _fail(db, "a_site", 1, T0 + 300)
    await _sweep(db, T0 + 300, mode="live")
    assert await _open_rows(db, en.PROPOSED_HASH) == []
    live = await _open_rows(db)
    assert len(live) == 1 and live[0]["priority"] == "critical"


@pytest.mark.asyncio
async def test_a_mode_change_pages_for_a_quiet_site_that_is_still_failing(db):
    """The reviewers' case: a proposed outage whose site last failed hours ago.
    Switching to live ends the proposed row and writes the critical one, because
    the site's last three attempts still failed."""
    for hours in (5, 3, 1.5):
        await _span(db, "x", T0 - hours * HOUR, ok=False)
    assert await _sweep(db, T0, mode="propose_only") == "paged"
    assert await _sweep(db, T0 + 300, mode="live") == "paged"
    assert await _open_rows(db, en.PROPOSED_HASH) == []
    (live,) = await _open_rows(db)
    assert live["priority"] == "critical" and "x" in live["content"]


@pytest.mark.parametrize(
    ("env", "cfg", "mode"),
    [
        ({en.ENV_KILL_SWITCH: "1"}, {"mode": "live"}, "off"),
        ({}, {"enabled": False}, "off"),
        ({}, {"mode": "bogus"}, "propose_only"),
        ({}, {"enabled": "false"}, "propose_only"),
        ({}, {"mode": False}, "off"),
        ({}, {}, "live"),
    ],
)
def test_effective_mode(monkeypatch, env, cfg, mode):
    monkeypatch.delenv(en.ENV_KILL_SWITCH, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(en, "load_config", lambda: {**en.DEFAULTS, **cfg})
    assert en.effective_mode() == mode


@pytest.mark.parametrize(
    ("changes", "ok"),
    [
        ({"mode": "live"}, True),
        ({"mode": "loud"}, False),
        ({"enabled": "yes"}, False),
        ({"exhausted_share": 1.5}, False),
        ({"exhausted_share": 0.9}, True),
        ({"min_calls": 2.5}, False),
        ({"window_minutes": 0}, False),
        ({"recent_minutes": True}, False),
        ({"surprise": 1}, False),
        ({"window_minutes": float("inf")}, False),
        ({"window_minutes": float("nan")}, False),
        ({"exhausted_share": float("nan")}, False),
        ({"cooldown_hours": 6}, True),
        ({"cooldown_hours": 0}, False),
        ({"cooldown_hours": float("inf")}, False),
        ({"cooldown_hours": 168}, True),
        ({"cooldown_hours": 169}, False),
        ({"window_minutes": 1440}, True),
        ({"window_minutes": 1441}, False),
    ],
)
def test_the_settings_validator(changes, ok):
    from genesis.mcp.health.settings import _validate_callsite_outage_notify

    assert (_validate_callsite_outage_notify(changes) == []) is ok


@pytest.mark.parametrize(
    ("current", "changes", "ok"),
    [
        ({}, {"recent_minutes": 60}, False),  # meets the default 60-minute window
        ({}, {"window_minutes": 15}, False),
        ({}, {"recent_minutes": 10}, True),
        ({"window_minutes": 30}, {"recent_minutes": 30}, False),
        ({"recent_minutes": 45}, {"window_minutes": 90}, True),
    ],
)
def test_the_validator_keeps_recency_below_the_window(monkeypatch, current, changes, ok):
    from genesis.mcp.health.settings import _validate_callsite_outage_notify

    monkeypatch.setattr(en, "load_config", lambda: {**en.DEFAULTS, **current})
    assert (_validate_callsite_outage_notify(changes) == []) is ok


@pytest.mark.parametrize(
    ("cfg", "expected"),
    [
        ({"window_minutes": 30}, {"window_minutes": 30}),
        ({"window_minutes": 0}, {"window_minutes": 60}),
        ({"exhausted_share": 1.2}, {"exhausted_share": 0.8}),
        ({"min_calls": True}, {"min_calls": 3}),
        ({"recent_minutes": "ten"}, {"recent_minutes": 15}),
        ({"min_calls": 2.5}, {"min_calls": 3}),
        ({"window_minutes": float("inf")}, {"window_minutes": 60}),
        ({"window_minutes": float("nan")}, {"window_minutes": 60}),
        ({"exhausted_share": float("nan")}, {"exhausted_share": 0.8}),
        ({"cooldown_hours": 6}, {"cooldown_hours": 6}),
        ({"cooldown_hours": -1}, {"cooldown_hours": 24}),
        ({"cooldown_hours": float("inf")}, {"cooldown_hours": 24}),
        ({"cooldown_hours": 169}, {"cooldown_hours": 24}),
        ({"cooldown_hours": 168}, {"cooldown_hours": 168}),
        ({"window_minutes": 1441}, {"window_minutes": 60}),
        ({"window_minutes": 1440}, {"window_minutes": 1440}),
        ({"recent_minutes": 60}, {"window_minutes": 60, "recent_minutes": 15}),
        ({"window_minutes": 10}, {"window_minutes": 60, "recent_minutes": 15}),
    ],
)
def test_invalid_numbers_fall_back_to_their_defaults(cfg, expected):
    got = en._settings({**en.DEFAULTS, **cfg})
    for key, value in expected.items():
        assert got[key] == value


@pytest.mark.parametrize(
    ("base", "overlay", "mode"),
    [
        ("mode: live\n", None, "live"),  # no overlay: nothing unreadable
        ("mode: live\n", "mode: propose_only\n", "propose_only"),
        ("mode: live\n", "mode: [\n", "propose_only"),  # the overlay may have said less than live
        ("mode: live\n", "- a list\n", "propose_only"),
        ("mode: [\n", None, "propose_only"),  # so may the base file
        ("mode: off\n", "mode: [\n", "off"),  # a readable off still wins
        (None, None, "live"),  # no file at all: the defaults
    ],
)
def test_an_unreadable_config_layer_never_leaves_the_mode_at_live(
    tmp_path, monkeypatch, base, overlay, mode
):
    monkeypatch.delenv(en.ENV_KILL_SWITCH, raising=False)
    base_path = tmp_path / "callsite_outage_notify.yaml"
    if base is not None:
        base_path.write_text(base)
    if overlay is not None:
        (tmp_path / "callsite_outage_notify.local.yaml").write_text(overlay)
    monkeypatch.setattr(en, "_base_path", lambda: base_path)
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: tmp_path / "user")
    assert en.effective_mode() == mode


def test_an_unreadable_config_warns_once_not_every_tick(tmp_path, monkeypatch, caplog):
    """The config is read twice a tick; a broken overlay must not log 576 times a day."""
    monkeypatch.delenv(en.ENV_KILL_SWITCH, raising=False)
    base_path = tmp_path / "callsite_outage_notify.yaml"
    base_path.write_text("mode: live\n")
    (tmp_path / "callsite_outage_notify.local.yaml").write_text("mode: [\n")
    monkeypatch.setattr(en, "_base_path", lambda: base_path)
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: tmp_path / "user")
    with caplog.at_level("WARNING", logger=en.__name__):
        for _ in range(4):
            assert en.effective_mode() == "propose_only"
    assert len([r for r in caplog.records if "propose_only" in r.getMessage()]) == 1


# ── the text ────────────────────────────────────────────────────────────────


def test_names_in_the_text_keep_a_fixed_alphabet():
    assert en._safe_name("bad\nname<script>") == "bad?name?script?"


def test_every_site_name_survives_the_page_cut():
    """The critical page keeps the first 200 characters: the count and every
    name come before any provider detail."""
    detail = "openrouter-free failed; 2 breaker open, 2 daily budget"
    text = en._outage_text(
        ["21_session_observer", "entity_adjudication"],
        "Dec 27 10:00 EST",
        {"21_session_observer": detail, "entity_adjudication": detail},
    )
    assert text.startswith("2 call sites out since Dec 27 10:00 EST")
    assert "21_session_observer" in text[:200] and "entity_adjudication" in text[:200]


@pytest.mark.asyncio
async def test_the_detail_says_which_providers_failed_and_why_others_were_skipped(db):
    await _exhausted_event(db, "x", T0 - 2 * HOUR, ["old-provider"], [])
    await _exhausted_event(
        db,
        "x",
        T0 - 60,
        ["openrouter-free"],
        [
            ("mistral-large-free", "breaker open"),
            ("mistral-medium-free", "breaker open"),
            ("groq-free", "daily budget spent"),
            ("gemini-free", "daily budget spent (after rate gate)"),
        ],
    )
    await _exhausted_event(db, "y", T0 - 50, ["other-provider"], [])  # same range, other site
    details = await en._site_details(db, {"x": (T0 - 90, T0 - 30)})
    assert details["x"] == "openrouter-free failed; 2 breaker open, 2 daily budget"
    assert "old-provider" not in details["x"] and "groq-free" not in details["x"]
    assert "other-provider" not in details["x"]


@pytest.mark.asyncio
async def test_a_rate_limit_hold_is_named_as_such(db):
    """The 429 outage this page exists for: providers skipped under the router's
    rate-limit hold, before and after the rate gate."""
    await _exhausted_event(
        db,
        "x",
        T0 - 60,
        ["openrouter-free"],
        [("groq-free", "rate-limit hold"), ("mistral-free", "rate-limit hold (after rate gate)")],
    )
    details = await en._site_details(db, {"x": (T0 - 90, T0 - 30)})
    assert details["x"] == "openrouter-free failed; 2 rate-limit hold"


@pytest.mark.asyncio
async def test_the_page_carries_the_detail_of_each_site_latest_failure(db):
    await _fail(db, "x", 5, T0)
    await _exhausted_event(db, "x", T0, ["openrouter-free"], [("groq-free", "breaker open")])
    await _sweep(db, T0)
    (row,) = await _open_rows(db)
    assert "x: openrouter-free failed; 1 breaker open." in row["content"]


@pytest.mark.asyncio
async def test_a_failed_detail_read_warns_once_and_still_pages(db, caplog):
    """The index the read names is missing: two sites fail to read, one warning,
    and the page still goes out with both names."""
    await _fail(db, "x", 5, T0)
    await _fail(db, "y", 5, T0)
    await db.execute("DROP INDEX idx_events_ts")
    await db.commit()
    with caplog.at_level("DEBUG", logger=en.__name__):
        await _sweep(db, T0)
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and "detail" in r.message]
    assert len(warnings) == 1
    (row,) = await _open_rows(db)
    assert row["content"].startswith("2 call sites out")


@pytest.mark.asyncio
async def test_a_tail_that_does_not_parse_falls_back_to_the_provider_list(db):
    stamp = datetime.fromtimestamp(T0 - 60, UTC).isoformat()
    await db.execute(
        "INSERT INTO events (id, timestamp, subsystem, severity, event_type, message, details)"
        " VALUES (?, ?, 'routing', 'error', 'all_exhausted', ?, ?)",
        (
            uuid.uuid4().hex,
            stamp,
            "All providers exhausted, in a format nobody wrote yet",
            json.dumps({"call_site": "x", "failed_providers": ["a-free", "b-free"]}),
        ),
    )
    await db.commit()
    details = await en._site_details(db, {"x": (T0 - 90, T0 - 30)})
    assert details["x"] == "providers exhausted: a-free, b-free"


# ── wiring ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.usefixtures("quiet_live_tick")
async def test_the_awareness_tick_runs_the_sweep(db, monkeypatch):
    from genesis.awareness.loop import AwarenessLoop

    def _fake_tracked_task(coro, *, name="", **kw):
        coro.close()

    monkeypatch.setattr("genesis.util.tasks.tracked_task", _fake_tracked_task)
    monkeypatch.setattr(
        "genesis.observability.service_status.collect_cc_tmp_usage",
        lambda: {"cc_tier": "green"},
    )
    seen = []

    async def fake_run_tick(passed_db):
        seen.append(passed_db)

    monkeypatch.setattr(en, "run_tick", fake_run_tick)
    loop = AwarenessLoop(db=db, collectors=[])
    await loop._on_tick()
    assert seen == [db]


@pytest.mark.asyncio
async def test_run_never_raises(db, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(en, "sweep", boom)
    await en.run(db)


@pytest.mark.asyncio
async def test_run_skips_unknown_unkeyed_and_filtered_sites(db, monkeypatch):
    import time
    from types import SimpleNamespace

    monkeypatch.setattr(en, "effective_mode", lambda: "live")
    monkeypatch.setattr(en, "load_config", lambda: dict(en.DEFAULTS))
    monkeypatch.setattr("genesis.observability.spans.is_enabled", lambda: True)
    providers = {
        "keyed": SimpleNamespace(has_api_key=True, is_free=True),
        "keyless": SimpleNamespace(has_api_key=False, is_free=True),
        "paid": SimpleNamespace(has_api_key=True, is_free=False),
    }
    sites = {
        "ok_site": SimpleNamespace(chain=["keyless", "keyed"], never_pays=False),
        "keyless_site": SimpleNamespace(chain=["keyless"], never_pays=False),
        "free_only_site": SimpleNamespace(chain=["keyless", "paid"], never_pays=True),
    }
    config = SimpleNamespace(providers=providers, call_sites=sites)

    class StubRouter:
        def health_snapshot(self):
            return config, {}

        def _filter_chain(self, site, cfg=None):
            cfg = cfg or config
            if site.never_pays:
                return [p for p in site.chain if cfg.providers[p].is_free]
            return list(site.chain)

    now = time.time()
    for site in ("ok_site", "keyless_site", "free_only_site", "unknown_site"):
        await _fail(db, site, 5, now)
    await en.run(db, router=StubRouter(), pipeline=FakePipeline())
    (row,) = await _open_rows(db)
    assert "ok_site" in row["content"]
    for absent in ("keyless_site", "free_only_site", "unknown_site"):
        assert absent not in row["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_run_passes_whether_spans_are_on(db, monkeypatch, enabled):
    monkeypatch.setattr(en, "effective_mode", lambda: "live")
    monkeypatch.setattr("genesis.observability.spans.is_enabled", lambda: enabled)
    seen = {}

    async def fake_sweep(db_, **kw):
        seen.update(kw)
        return "idle"

    monkeypatch.setattr(en, "sweep", fake_sweep)
    await en.run(db)
    assert seen["spans_enabled"] is enabled
