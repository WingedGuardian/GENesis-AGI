"""One page per outage for call sites whose providers keep failing (#6115).

The provider-outage page (``routing/escalation.py``) sees only providers whose
circuit breaker trips. A provider that answers 429 is never counted as a breaker
failure, so an outage made of 429 answers opens no record there, and the
call-site alerts in ``mcp/health/errors.py`` are dashboard-only by design. This
module is the one route by which such an outage reaches the owner.

**Where the outcomes come from.** ``Router.route_call`` writes one ``llm.call``
span per routed call to ``otel_spans``. Only spans carrying an ``attempts``
attribute count: the router sets it on the success and exhaustion returns, so a
call that was never attempted (shed by degradation, an unknown site), was
cancelled (written ``ok``), or raised is not read as either outcome. Spans are
written by every process that boots the runtime under ``process='server'``, so
that filter separates nothing today; MCP child processes write no spans. With
spans switched off (``spans.enabled: false`` or ``GENESIS_SPANS_DISABLED``) the
sweep has no evidence and changes nothing.

**Who is failing.** Two rules, both read from a site's attempted calls in the
last day (owner, 2026-12-27 and 2026-12-28):

- *A busy site* is failing when, over the last ``window_minutes``, it made at
  least ``min_calls`` attempted calls, at least ``exhausted_share`` of them
  failed, the latest failure is under ``recent_minutes`` old, and the earliest
  is at least ``window - recent`` old: failing for that long and still failing,
  so a short burst never pages.
- *A rarely called site* is failing when its latest attempts within the day
  are a run of at least ``min_calls`` failures spanning at least
  ``window - recent`` from first to last: it failed, and failed again that
  much later. One quick burst (a failed batch, a job's retries) is not an
  outage. The run ends at its first success; a site with fewer than
  ``min_calls`` attempts in a day (a once-a-day job) never counts.

**When the outage is over.** There is no second rule for "still out". During a
real outage providers come back for an hour and fail again, so any test of
"failing right now" flaps, and a rule looser than the opening rules disagreed
with them at every edge. The outage stays open until no site has been failing
for ``cooldown_hours`` (24 by default). The sweep remembers the last sweep at
which a site was failing; after a restart it finds that moment in the spans, at
the tick's own five-minute steps and by today's eligibility. A rarely called
site that stops being called while its run of failures stands keeps counting as
failing until enough of that run has aged out of the day (fewer than
``min_calls`` left, or the rest no longer spanning long enough), so the outage
can stay open up to a day past its last attempt before the cool-down starts.

**One outage at a time.** The rows follow the period identity scheme in
``db/crud/observations.py``: while a site is failing, the open row is refreshed
(:func:`observations.refresh_open_expiry`), else :func:`resume_period` decides
(a row it reopens gets the current text), else one row is created, which pages
once (``_critical_observations_job``). At the end of the cool-down the period
ends (:func:`end_period`) with one message that says only what was observed:
no call site has met the failing rule for that long. It goes out only for an
outage whose page reached the owner. While a row is open and over a day old and
a site is failing, one reminder a day, sent best effort and retried by the
sweep an hour after a failed send.

**Lever.** ``config/callsite_outage_notify.yaml`` (settings domain
``callsite_outage_notify``): ``live`` writes the row critical and sends the
reminder and the closing message; ``propose_only`` writes it high under its own
identity, which the morning report lists once, and sends nothing itself;
``off`` ends any open outage silently. Changing the mode mid-outage ends the
other mode's row and writes a fresh one for the sites failing then (a change
made during the cool-down, with nothing failing, ends the outage with no
closing message). Invalid
values, and a config layer that exists but cannot be read, give
``propose_only``; ``GENESIS_CALLSITE_OUTAGE_NOTIFY_DISABLED=1`` forces off.

Not covered: call sites outside the router (``dispatch: cli`` reflections, Claude
Code and embedding sites that record their own last run), calls made from MCP
child processes, and a site attempted fewer than ``min_calls`` times a day.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import math
import os
import re
import time
import uuid
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from genesis._config_overlay import merge_local_overlay
from genesis.env import repo_root

logger = logging.getLogger(__name__)

SOURCE = "callsite_outage_notify"
TYPE = "infrastructure_alert"
# Fixed identities (not hex digests, so no observation_write hash can collide).
LIVE_HASH = "alert:callsite-outage"
PROPOSED_HASH = "alert:callsite-outage:proposed"
ENDED_HASH = "alert:callsite-outage:ended"
REMINDER_SIGNAL = "callsite_outage_reminder"
RECOVERED_SIGNAL = "callsite_outage_recovered"
REMINDER_TOPIC = "Call sites still out"
OVER_TOPIC = "Call-site outage over"
ENV_KILL_SWITCH = "GENESIS_CALLSITE_OUTAGE_NOTIFY_DISABLED"
MODES = ("off", "propose_only", "live")
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "mode": "live",
    "window_minutes": 60,
    "min_calls": 3,
    "exhausted_share": 0.8,
    "recent_minutes": 15,
    "cooldown_hours": 24,
}
# The evidence the rarely-called-site rule reads: a site's attempts in the last day.
_DAY_S = 24 * 3600
# How finely the sweep looks back for the last time a site was failing, when it
# has no memory of it (after a restart): the awareness tick's own cadence, so
# the look-back sees what the sweeps before the restart saw.
_SCAN_STEP_S = 300
# Upper bounds. The window cannot exceed the day of evidence the rules read;
# the look-back after a restart reads cool-down plus a day of spans, which
# must stay inside the span retention (14 days by default).
MAX_WINDOW_MINUTES = 24 * 60
MAX_COOLDOWN_HOURS = 7 * 24
_REMINDER_AFTER_S = 24 * 3600
_REMINDER_EVERY_S = 20 * 3600
_REMINDER_RETRY_S = 3600  # after a send that failed (not one suppressed as a duplicate)
_REFRESH_EVERY_S = 3600
_CONFIG_NAME = "callsite_outage_notify.yaml"
_UNREADABLE = "_unreadable"  # set by load_config when an existing layer could not be read
_NAME_RE = re.compile(r"[^A-Za-z0-9_.\-]")
_LIST_LIMIT = 8
# The router's skip reasons (``Router._route_call_inner``), shortened for a page.
_SKIP_WORDS = (
    ("breaker open", "breaker open"),
    ("daily budget spent", "daily budget"),
    ("budget exceeded", "budget exceeded"),
    ("no API key", "no API key"),
    ("no checked HTTP transport", "no transport"),
    ("rate-limit hold", "rate-limit hold"),
)
_FAILED_RE = re.compile(r"; failed: (.*?)(?=; skipped: |\)$)")
_SKIPPED_RE = re.compile(r"; skipped: (.*)\)$")
_ENTRY_RE = re.compile(r"^(\S+) \((.+)\)$")
_MORE_RE = re.compile(r"^\+(\d+) more$")

_last_out_at: float | None = None
_last_reminder_at = 0.0
_last_refresh_at = 0.0
_spans_off_warned = False
_detail_failure_warned = False
_config_warned: set[str] = set()


def reset() -> None:
    """Forget the in-memory counters (tests; a restart does the same)."""
    global _last_out_at, _last_reminder_at, _last_refresh_at  # noqa: PLW0603
    global _spans_off_warned, _detail_failure_warned  # noqa: PLW0603
    _last_out_at = None
    _last_reminder_at = 0.0
    _last_refresh_at = 0.0
    _spans_off_warned = False
    _detail_failure_warned = False
    _config_warned.clear()


Outcome = tuple[float, bool, float]  # (span start, ok, span end), epoch seconds


async def _site_outcomes(db, now: float, lookback_s: float) -> dict[str, list[Outcome]]:
    """Each call site's attempted outcomes since ``now - lookback_s``, oldest first."""
    cursor = await db.execute(
        "SELECT coalesce(call_site, json_extract(attributes_json, '$.call_site')),"
        " status, start_unix_us, end_unix_us FROM otel_spans"
        " WHERE name = 'llm.call' AND process = 'server'"
        " AND start_unix_us > ? AND start_unix_us <= ?"
        " AND json_extract(attributes_json, '$.attempts') IS NOT NULL"
        " ORDER BY start_unix_us",
        (int((now - lookback_s) * 1_000_000), int(now * 1_000_000)),
    )
    outcomes: dict[str, list[Outcome]] = {}
    for site, status, start_us, end_us in await cursor.fetchall():
        if site:
            start = start_us / 1_000_000
            end = end_us / 1_000_000 if end_us else start
            outcomes.setdefault(str(site), []).append((start, status == "ok", end))
    return outcomes


def out_sites(
    outcomes: dict[str, list[Outcome]],
    now: float,
    *,
    eligible: Callable[[str], bool] | None = None,
    settings: dict[str, Any] | None = None,
) -> list[str]:
    """The call sites failing at ``now``, sorted: the busy rule or the rare rule.

    Reads only calls at or before ``now``, so it can be asked about a past moment.
    """
    cfg = settings or DEFAULTS
    window_s = float(cfg["window_minutes"]) * 60
    recent_s = float(cfg["recent_minutes"]) * 60
    min_calls = int(cfg["min_calls"])
    share = float(cfg["exhausted_share"])
    out = []
    for site, calls in outcomes.items():
        if eligible is not None and not eligible(site):
            continue
        day = [c for c in calls if now - _DAY_S <= c[0] <= now]
        if _opens_busy(day, now, min_calls, share, window_s, recent_s) or _opens_rare(
            day, min_calls, window_s - recent_s
        ):
            out.append(site)
    return sorted(out)


def _opens_busy(
    calls: list[Outcome], now: float, min_calls: int, share: float, window_s: float, recent_s: float
) -> bool:
    """Over the window: enough attempts, mostly failed, still failing, and failing for a while."""
    window = [(c[0], c[1]) for c in calls if now - window_s <= c[0] <= now]
    failed = [t for t, ok in window if not ok]
    if not failed or len(window) < min_calls or len(failed) / len(window) < share:
        return False
    return now - max(failed) <= recent_s and now - min(failed) >= window_s - recent_s


def _opens_rare(calls: list[Outcome], min_calls: int, span_s: float) -> bool:
    """A rarely called site: its latest attempts in the day are a run of at
    least ``min_calls`` failures that spans at least ``span_s`` from its first
    to its last. One quick burst (a failed batch, a job's retries) is not an
    outage; failing again that much later is (owner, 2026-12-28).
    """
    run = []
    for call in reversed(calls):
        if call[1]:
            break
        run.append(call)
    return len(run) >= min_calls and run[0][0] - run[-1][0] >= span_s


def _last_failing_at(
    outcomes: dict[str, list[Outcome]],
    now: float,
    cooldown_s: float,
    *,
    eligible: Callable[[str], bool] | None,
    settings: dict[str, Any],
) -> float | None:
    """The latest moment in the cool-down at which a site was failing, to
    ``_SCAN_STEP_S``; None when none was. Used once after a restart, when the
    sweep has no memory of when it last saw a failing site. It judges past
    moments by today's eligibility: a site since removed from the routing
    config, or left without a keyed provider, is not looked for."""
    # Each step looks at one day of each site's calls, cut out by bisection:
    # the whole look-back would otherwise be re-read at every step.
    times = {site: [c[0] for c in calls] for site, calls in outcomes.items()}
    moment = now - _SCAN_STEP_S
    while moment > now - cooldown_s:
        day = {
            site: calls[
                bisect_left(times[site], moment - _DAY_S) : bisect_right(times[site], moment)
            ]
            for site, calls in outcomes.items()
        }
        if out_sites(day, moment, eligible=eligible, settings=settings):
            return moment
        moment -= _SCAN_STEP_S
    return None


def _safe_name(name: str) -> str:
    return _NAME_RE.sub("?", name)[:64]


def _skip_word(reason: str) -> str:
    for prefix, word in _SKIP_WORDS:
        if reason.startswith(prefix):
            return word
    return "other"


def _detail(message: str, details: dict) -> str:
    """One site's provider detail from its latest ``all_exhausted`` event."""
    message = message.rstrip()
    failed_m = _FAILED_RE.search(message)
    skipped_m = _SKIPPED_RE.search(message)
    if " walkable" in message and (failed_m or skipped_m):
        parts = []
        if failed_m:
            names = []
            for entry in failed_m.group(1).split(", "):
                more = _MORE_RE.match(entry)
                names.append(f"+{more.group(1)} more" if more else _safe_name(entry))
            parts.append(f"{', '.join(names)} failed")
        if skipped_m:
            counts: dict[str, int] = {}
            for entry in skipped_m.group(1).split(", "):
                more = _MORE_RE.match(entry)
                if more:
                    counts["other"] = counts.get("other", 0) + int(more.group(1))
                    continue
                m = _ENTRY_RE.match(entry)
                word = _skip_word(m.group(2)) if m else "other"
                counts[word] = counts.get(word, 0) + 1
            parts.append(", ".join(f"{n} {word}" for word, n in counts.items()))
        return "; ".join(parts)
    providers = details.get("failed_providers") if isinstance(details, dict) else None
    if isinstance(providers, list) and providers:
        return "providers exhausted: " + ", ".join(_safe_name(str(p)) for p in providers[:5])
    return ""


def _latest_failures(
    outcomes: dict[str, list[Outcome]], sites: list[str]
) -> dict[str, tuple[float, float]]:
    """Each site's latest failed call as (span start, span end)."""
    latest = {}
    for site in sites:
        failed = [c for c in outcomes.get(site, ()) if not c[1]]
        if failed:
            latest[site] = (failed[-1][0], failed[-1][2])
    return latest


async def _site_details(db, failures: dict[str, tuple[float, float]]) -> dict[str, str]:
    """Each site's provider detail from the ``all_exhausted`` event of its latest failed call.

    The router emits that event inside the call, so it lies within the call's
    span: one short range of the timestamp index per site, not a scan of the
    whole event log over the outage's lookback.
    """
    global _detail_failure_warned  # noqa: PLW0603
    out: dict[str, str] = {}
    for site, (start, end) in failures.items():
        try:
            cursor = await db.execute(
                "SELECT message, details FROM events INDEXED BY idx_events_ts"
                " WHERE timestamp >= ? AND timestamp <= ? AND event_type = 'all_exhausted'"
                " ORDER BY timestamp DESC",
                (
                    datetime.fromtimestamp(start, UTC).isoformat(),
                    datetime.fromtimestamp(end + 1, UTC).isoformat(),
                ),
            )
            for message, raw in await cursor.fetchall():
                try:
                    details = json.loads(raw) if raw else {}
                except (TypeError, ValueError):
                    continue
                if isinstance(details, dict) and details.get("call_site") == site:
                    if text := _detail(message or "", details):
                        out[site] = text
                    break
        except Exception:
            # Best effort: the page still names the site. Loud once per process,
            # so a broken read is seen without a warning every five minutes.
            if not _detail_failure_warned:
                _detail_failure_warned = True
                logger.warning(
                    "Call-site outage provider detail unavailable for %s", site, exc_info=True
                )
            else:
                logger.debug(
                    "Call-site outage provider detail unavailable for %s", site, exc_info=True
                )
    return out


def _outage_text(sites: list[str], since: str | None, details: dict[str, str]) -> str:
    """Count, start and every name first: the page keeps only 200 characters."""
    noun = "call site" if len(sites) == 1 else "call sites"
    head = f"{len(sites)} {noun} out"
    head += f" since {since}" if since else ", mostly failing"
    shown = sites[:_LIST_LIMIT]
    names = ", ".join(_safe_name(s) for s in shown)
    if len(sites) > _LIST_LIMIT:
        names += f" and {len(sites) - _LIST_LIMIT} more"
    text = f"{head}: {names}. Every provider exhausted."
    for site in shown:
        if details.get(site):
            text += f" {_safe_name(site)}: {details[site]}."
    return text


def _local_time(iso: str | None) -> str | None:
    if not iso:
        return None
    try:
        from zoneinfo import ZoneInfo

        from genesis.env import user_timezone

        moment = datetime.fromisoformat(iso).astimezone(ZoneInfo(user_timezone()))
        return moment.strftime("%b %d %H:%M %Z")
    except Exception:
        return None


def _age_text(seconds: float) -> str:
    hours = seconds / 3600
    if hours < 48:
        return f"{max(1, round(hours))} h"
    return f"{hours / 24:.1f} days"


async def _latest(db, content_hash: str) -> dict | None:
    """The newest row under an identity, open or not."""
    from genesis.db.crud import observations

    return await observations.latest_by_hash(db, source=SOURCE, content_hash=content_hash)


async def _end(db, content_hash: str, notes: str) -> int:
    from genesis.db.crud import observations

    return await observations.end_period(
        db,
        source=SOURCE,
        type=TYPE,
        content_hash=content_hash,
        ended_hash=ENDED_HASH,
        resolved_at=datetime.now(UTC).isoformat(),
        resolution_notes=notes,
    )


async def _send(pipeline, text: str, signal_type: str, topic: str, *, best_effort: bool = False):
    """Submit one message; returns the outreach status (None when unknown).

    ``best_effort`` keeps a failed send out of the pipeline's retry queue, for
    a message whose retry the sweep owns (the reminder).
    """
    from genesis.outreach.types import OutreachCategory, OutreachRequest

    result = await pipeline.submit_raw(
        text,
        OutreachRequest(
            category=OutreachCategory.BLOCKER,
            topic=topic,
            context=text,
            salience_score=1.0,
            signal_type=signal_type,
            source_id=f"{signal_type}:{int(time.time())}",
        ),
        best_effort=best_effort,
    )
    return getattr(result, "status", None)


async def sweep(
    db,
    *,
    mode: str,
    pipeline=None,
    eligible: Callable[[str], bool] | None = None,
    now: float | None = None,
    settings: dict[str, Any] | None = None,
    spans_enabled: bool = True,
) -> str:
    """One pass; returns what it did (for the log and tests)."""
    global _last_out_at, _last_refresh_at, _spans_off_warned  # noqa: PLW0603
    from genesis.db.crud import observations

    now = time.time() if now is None else now
    if mode == "off":
        _last_out_at = None
        ended = await _end(db, LIVE_HASH, "callsite outage notify turned off")
        ended += await _end(db, PROPOSED_HASH, "callsite outage notify turned off")
        return "off-ended" if ended else "off"
    if not spans_enabled:
        # No evidence either way: an open outage is left as it is, and the
        # cool-down does not run while nothing can be seen.
        _last_out_at = now
        if not _spans_off_warned:
            _spans_off_warned = True
            logger.warning("Call-site outage page needs trace spans, which are off; it is idle")
        return "no-spans"

    live = mode == "live"
    this_hash, other_hash = (LIVE_HASH, PROPOSED_HASH) if live else (PROPOSED_HASH, LIVE_HASH)
    # A mode change mid-outage: the other mode's period ends silently, and the
    # sites still failing get a fresh row in this mode (live then pages once).
    if await _latest(db, other_hash) is not None:
        await _end(db, other_hash, f"callsite outage notify mode changed to {mode}")

    # The period is in progress while its newest row is under this identity,
    # open or not: a dismissed or TTL-closed row still belongs to this outage,
    # and only end_period (below) moves it away so the next outage pages.
    cfg = settings or DEFAULTS
    window_s = float(cfg["window_minutes"]) * 60
    cooldown_s = float(cfg["cooldown_hours"]) * 3600
    latest = await _latest(db, this_hash)
    row = latest if latest is not None and not latest.get("resolved") else None
    outcomes = await _site_outcomes(db, now, max(_DAY_S, window_s))
    sites = out_sites(outcomes, now, eligible=eligible, settings=cfg)
    if sites:
        _last_out_at = now
        details = await _site_details(db, _latest_failures(outcomes, sites))
        if row is not None:
            text = _outage_text(sites, _local_time(row.get("created_at")), details)
            if row.get("content") != text or now - _last_refresh_at >= _REFRESH_EVERY_S:
                _last_refresh_at = now
                await observations.refresh_open_expiry(
                    db,
                    source=SOURCE,
                    type=TYPE,
                    content_hash=this_hash,
                    content=text,
                )
            if live and pipeline is not None:
                await _maybe_remind(pipeline, row, sites, now)
            return "held"
        if latest is not None:
            await observations.resume_period(db, source=SOURCE, type=TYPE, content_hash=this_hash)
            # A row it reopened (closed before it paged, or by the TTL) may page
            # before the next tick: give it the current sites, not its old text.
            reopened = await _latest(db, this_hash)
            if reopened is not None and not reopened.get("resolved"):
                _last_refresh_at = now
                await observations.refresh_open_expiry(
                    db,
                    source=SOURCE,
                    type=TYPE,
                    content_hash=this_hash,
                    content=_outage_text(sites, _local_time(reopened.get("created_at")), details),
                )
            return "resumed"
        written = await observations.create(
            db,
            id=str(uuid.uuid4()),
            source=SOURCE,
            type=TYPE,
            content=_outage_text(sites, None, details),
            priority="critical" if live else "high",
            created_at=datetime.now(UTC).isoformat(),
            content_hash=this_hash,
            skip_if_duplicate=True,
            origin_class="first_party",
        )
        if written:
            _last_refresh_at = now
            logger.warning("Call-site outage: %d site(s) out: %s", len(sites), ", ".join(sites))
        return "paged" if written else "held"

    # No site is failing now. The outage is over once none has been for the whole
    # cool-down: providers that come back for an hour and fail again are one
    # outage, and there is no second rule for "still out" to disagree with the
    # opening rules (owner, 2026-12-28).
    if latest is None:
        _last_out_at = None
        return "idle"
    if _last_out_at is None:
        # No memory of the last failing sweep (a restart): find it in the spans.
        # Off the event loop: a few hundred evaluations over two days of spans.
        wide = await _site_outcomes(db, now, cooldown_s + max(_DAY_S, window_s))
        found = await asyncio.to_thread(
            _last_failing_at, wide, now, cooldown_s, eligible=eligible, settings=cfg
        )
        _last_out_at = found if found is not None else now - cooldown_s
    if now - _last_out_at < cooldown_s:
        return "cooling"
    _last_out_at = None
    paged = bool(latest.get("surfaced_at"))
    started = latest.get("created_at")
    hours = f"{float(cfg['cooldown_hours']):g}"
    ended = await _end(db, this_hash, f"no call site has met the failing rule for {hours} hours")
    # The end is news only for an outage the owner was told about.
    if ended and paged and live and pipeline is not None:
        age = None
        with contextlib.suppress(TypeError, ValueError):
            age = datetime.now(UTC).timestamp() - datetime.fromisoformat(started).timestamp()
        after = f" after {_age_text(age)}" if age else ""
        text = f"Call-site outage over{after}: no call site has met the failing rule for {hours} hours."
        try:
            await _send(pipeline, text, RECOVERED_SIGNAL, OVER_TOPIC)
        except Exception:
            logger.warning("Call-site outage closing message failed", exc_info=True)
    return "ended" if ended else "idle"


async def _maybe_remind(pipeline, row: dict, sites: list[str], now: float) -> None:
    global _last_reminder_at  # noqa: PLW0603
    try:
        age = datetime.now(UTC).timestamp() - datetime.fromisoformat(row["created_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return
    if age < _REMINDER_AFTER_S or now - _last_reminder_at < _REMINDER_EVERY_S:
        return
    noun = "call site" if len(sites) == 1 else "call sites"
    text = f"Still out after {_age_text(age)}: {len(sites)} {noun} mostly failing ({', '.join(_safe_name(s) for s in sites[:_LIST_LIMIT])})."
    # Delivered, or suppressed because one went out within the dedup window
    # (after a restart the in-memory clock is empty): wait the full interval.
    # Anything else failed: try again in an hour, not every sweep.
    from genesis.outreach.types import OutreachStatus

    try:
        # Best effort: the sweep owns this retry, so the pipeline must not queue
        # a second one (a queued copy could also arrive after recovery).
        status = await _send(pipeline, text, REMINDER_SIGNAL, REMINDER_TOPIC, best_effort=True)
    except Exception:
        logger.warning("Call-site outage reminder failed", exc_info=True)
        status = None
    if status in (OutreachStatus.DELIVERED, OutreachStatus.REJECTED, OutreachStatus.IGNORED):
        _last_reminder_at = now
    else:
        _last_reminder_at = now - _REMINDER_EVERY_S + _REMINDER_RETRY_S


# ── the lever ───────────────────────────────────────────────────────────────


def _base_path() -> Path:
    return repo_root() / "config" / _CONFIG_NAME


def _warn_config_once(problem: str) -> None:
    """One warning per distinct problem per process: the config is read twice a tick."""
    if problem not in _config_warned:
        _config_warned.add(problem)
        logger.warning("callsite_outage_notify %s; mode degrades to propose_only", problem)


def load_config() -> dict[str, Any]:
    """Defaults, then the repo file, then its local overlay; read every call.

    A layer that exists but cannot be read (or is not a mapping) may have been
    the one that said ``propose_only`` or ``off``, so it must not leave the mode
    at the ``live`` default: the result carries ``_UNREADABLE`` and
    :func:`effective_mode` degrades it. An absent file is not that.
    """
    merged = copy.deepcopy(DEFAULTS)
    base: dict[str, Any] = {}
    unreadable = False
    try:
        loaded = yaml.safe_load(_base_path().read_text())
        if isinstance(loaded, dict):
            base = loaded
        elif loaded is not None:
            unreadable = True
            _warn_config_once(f"config at {_base_path()} is not a mapping")
    except FileNotFoundError:
        pass
    except Exception as exc:
        unreadable = True
        _warn_config_once(f"config unreadable at {_base_path()}: {type(exc).__name__}")
    try:
        base = merge_local_overlay(base, _base_path(), strict=True)
    except Exception as exc:
        unreadable = True
        _warn_config_once(f"overlay unreadable: {type(exc).__name__}: {exc}")
    merged.update(base)
    if unreadable:
        merged[_UNREADABLE] = True
    return merged


def effective_mode() -> str:
    """The mode after every degradation rule (as provider_notify_config)."""
    if os.environ.get(ENV_KILL_SWITCH) == "1":
        return "off"
    cfg = load_config()
    enabled = cfg.get("enabled", True)
    if not isinstance(enabled, bool):
        logger.warning("callsite_outage_notify enabled=%r is not a boolean; propose_only", enabled)
        return "propose_only"
    if not enabled:
        return "off"
    mode = cfg.get("mode")
    if mode is False or mode == "off":
        return "off"
    if cfg.get(_UNREADABLE):
        # What the unreadable layer said is unknown: never more than proposals.
        return "propose_only"
    if mode not in MODES:
        logger.warning("callsite_outage_notify mode %r is invalid; propose_only", mode)
        return "propose_only"
    return str(mode)


def _settings(cfg: dict[str, Any]) -> dict[str, Any]:
    """The numeric settings, each falling back to its default when invalid."""
    out = dict(DEFAULTS)
    for key in (
        "window_minutes",
        "min_calls",
        "exhausted_share",
        "recent_minutes",
        "cooldown_hours",
    ):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        if not math.isfinite(value) or value <= 0:
            continue
        if key == "exhausted_share" and value > 1:
            continue
        if key == "min_calls" and not isinstance(value, int):
            continue
        if key == "window_minutes" and value > MAX_WINDOW_MINUTES:
            continue
        if key == "cooldown_hours" and value > MAX_COOLDOWN_HOURS:
            continue
        out[key] = value
    if out["recent_minutes"] >= out["window_minutes"]:
        # The span rule needs a window longer than the recency limit, or a
        # short burst pages: fall back to the defaults for both.
        logger.warning(
            "callsite_outage_notify recent_minutes %s is not below window_minutes %s; using defaults",
            out["recent_minutes"],
            out["window_minutes"],
        )
        out["window_minutes"] = DEFAULTS["window_minutes"]
        out["recent_minutes"] = DEFAULTS["recent_minutes"]
    return out


async def run(db, router=None, pipeline=None) -> None:
    """The awareness tick's call: never raises."""
    try:
        from genesis.observability import spans as _spans

        mode = effective_mode()
        settings = _settings(load_config())

        eligible = None
        if router is not None:
            config, _ = router.health_snapshot()

            def eligible(site: str) -> bool:
                cs = config.call_sites.get(site)
                if cs is None:
                    return False
                return any(
                    getattr(config.providers.get(name), "has_api_key", False)
                    for name in router._filter_chain(cs, config)
                )

        action = await sweep(
            db,
            mode=mode,
            pipeline=pipeline,
            eligible=eligible,
            settings=settings,
            spans_enabled=_spans.is_enabled(),
        )
        if action not in ("idle", "off", "held", "resumed", "cooling", "no-spans"):
            logger.info("Call-site outage sweep: %s (mode=%s)", action, mode)
    except Exception:
        logger.warning("Call-site outage sweep failed", exc_info=True)


async def run_tick(db) -> None:
    """The awareness tick's entry: reads the runtime's router and pipeline."""
    if db is None:
        return
    try:
        from genesis.runtime import GenesisRuntime

        rt = GenesisRuntime.peek()
        router = getattr(rt, "router", None)
        pipeline = getattr(rt, "outreach_pipeline", None)
    except Exception:
        router = pipeline = None
    await run(db, router=router, pipeline=pipeline)
