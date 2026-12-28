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

**Who is out.** Opening an outage: over the last ``window_minutes`` a site made
at least ``min_calls`` attempted calls, at least ``exhausted_share`` of them
failed, the latest failure is under ``recent_minutes`` old, and the earliest is
at least ``window - recent`` old, so a short burst never pages. While an outage
is open a site also stays out while its last real attempts over a day are still
mostly failing (it made at least ``min_calls`` attempts in the day, the latest
failed, and ``exhausted_share`` of its last ``min_calls`` did): a site shed by
degradation or called rarely does not "recover" merely because nothing was
tried, and one failed run of a daily site never holds an outage open. Any
eligible site meeting that joins the outage's text (owner, 2026-12-27).

**One outage at a time.** The rows follow the period identity scheme in
``db/crud/observations.py``: while anything is out, the open row is refreshed
(:func:`observations.refresh_open_expiry`), else :func:`resume_period` decides,
else one row is created, which pages once (``_critical_observations_job``).
Recovery is :func:`end_period` after two clean sweeps; the recovery message goes
out only for an outage whose page reached the owner. While a row is open and
over a day old, one reminder a day.

**Lever.** ``config/callsite_outage_notify.yaml`` (settings domain
``callsite_outage_notify``): ``live`` writes the row critical and sends the
reminder and recovery; ``propose_only`` writes it high under its own identity,
which the morning report lists once, and sends nothing itself; ``off`` ends any
open outage silently. Changing the mode mid-outage starts a fresh row in the new
mode. Invalid values read as ``propose_only``;
``GENESIS_CALLSITE_OUTAGE_NOTIFY_DISABLED=1`` forces off.

Not covered: call sites outside the router (``dispatch: cli`` reflections, Claude
Code and embedding sites that record their own last run) and calls made from MCP
child processes.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import re
import time
import uuid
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
RECOVERED_TOPIC = "Call sites recovered"
ENV_KILL_SWITCH = "GENESIS_CALLSITE_OUTAGE_NOTIFY_DISABLED"
MODES = ("off", "propose_only", "live")
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "mode": "live",
    "window_minutes": 60,
    "min_calls": 3,
    "exhausted_share": 0.8,
    "recent_minutes": 15,
}
# How far back an open outage looks for a site's last real attempts (owner,
# 2026-12-27): a day, so a stretch with nothing attempted is never recovery.
_HOLD_LOOKBACK_S = 24 * 3600
_CLEAN_SWEEPS_TO_RECOVER = 2
_REMINDER_AFTER_S = 24 * 3600
_REMINDER_EVERY_S = 20 * 3600
_REMINDER_RETRY_S = 3600  # after a send that failed (not one suppressed as a duplicate)
_REFRESH_EVERY_S = 3600
_CONFIG_NAME = "callsite_outage_notify.yaml"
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

_clean_sweeps = 0
_last_reminder_at = 0.0
_last_refresh_at = 0.0
_spans_off_warned = False
_detail_failure_warned = False


def reset() -> None:
    """Forget the in-memory counters (tests; a restart does the same)."""
    global _clean_sweeps, _last_reminder_at, _last_refresh_at  # noqa: PLW0603
    global _spans_off_warned, _detail_failure_warned  # noqa: PLW0603
    _clean_sweeps = 0
    _last_reminder_at = 0.0
    _last_refresh_at = 0.0
    _spans_off_warned = False
    _detail_failure_warned = False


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
    holding: bool = False,
) -> list[str]:
    """The call sites that are out at ``now``, sorted (rules in the module docstring)."""
    cfg = settings or DEFAULTS
    window_s = float(cfg["window_minutes"]) * 60
    recent_s = float(cfg["recent_minutes"]) * 60
    min_calls = int(cfg["min_calls"])
    share = float(cfg["exhausted_share"])
    out = []
    for site, calls in outcomes.items():
        if eligible is not None and not eligible(site):
            continue
        if holding and len(calls) >= min_calls and not calls[-1][1]:
            last = calls[-min_calls:]
            if sum(1 for c in last if not c[1]) / len(last) >= share:
                out.append(site)
                continue
        window = [(c[0], c[1]) for c in calls if now - window_s <= c[0] <= now]
        failed = [t for t, ok in window if not ok]
        if not failed or len(window) < min_calls:
            continue
        if len(failed) / len(window) < share:
            continue
        if now - max(failed) > recent_s:
            continue
        if now - min(failed) < window_s - recent_s:
            continue
        out.append(site)
    return sorted(out)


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
    head += f" since {since}" if since else ", mostly failing over the last hour"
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


async def _send(pipeline, text: str, signal_type: str, topic: str):
    """Submit one message; returns the outreach status (None when unknown)."""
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
    global _clean_sweeps, _last_refresh_at, _spans_off_warned  # noqa: PLW0603
    from genesis.db.crud import observations

    now = time.time() if now is None else now
    if mode == "off":
        _clean_sweeps = 0
        ended = await _end(db, LIVE_HASH, "callsite outage notify turned off")
        ended += await _end(db, PROPOSED_HASH, "callsite outage notify turned off")
        return "off-ended" if ended else "off"
    if not spans_enabled:
        # No evidence either way: an open outage is left as it is.
        if not _spans_off_warned:
            _spans_off_warned = True
            logger.warning("Call-site outage page needs trace spans, which are off; it is idle")
        return "no-spans"

    live = mode == "live"
    this_hash, other_hash = (LIVE_HASH, PROPOSED_HASH) if live else (PROPOSED_HASH, LIVE_HASH)
    # A mode change mid-outage: the other mode's period ends silently, so the
    # row for this mode is written fresh (live then pages once).
    if await _latest(db, other_hash) is not None:
        await _end(db, other_hash, f"callsite outage notify mode changed to {mode}")

    # The period is in progress while its newest row is under the live identity,
    # open or not: a dismissed or TTL-closed row still belongs to this outage,
    # and only end_period (below) moves it away so the next outage pages.
    cfg = settings or DEFAULTS
    window_s = float(cfg["window_minutes"]) * 60
    latest = await _latest(db, this_hash)
    holding = latest is not None
    lookback_s = max(_HOLD_LOOKBACK_S, window_s) if holding else window_s
    row = latest if latest is not None and not latest.get("resolved") else None
    outcomes = await _site_outcomes(db, now, lookback_s)
    sites = out_sites(outcomes, now, eligible=eligible, settings=cfg, holding=holding)
    if sites:
        _clean_sweeps = 0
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

    # Nothing out. Recovery needs a period in progress and two clean sweeps in a row.
    if latest is None:
        _clean_sweeps = 0
        return "idle"
    _clean_sweeps += 1
    if _clean_sweeps < _CLEAN_SWEEPS_TO_RECOVER:
        return "clearing"
    _clean_sweeps = 0
    paged = bool(latest.get("surfaced_at"))
    started = latest.get("created_at")
    ended = await _end(db, this_hash, "every call site has a working provider again")
    # Recovery is news only for an outage the owner was told about.
    if ended and paged and live and pipeline is not None:
        age = None
        with contextlib.suppress(TypeError, ValueError):
            age = datetime.now(UTC).timestamp() - datetime.fromisoformat(started).timestamp()
        text = "Call sites recovered: every call site has a working provider again" + (
            f" after {_age_text(age)}." if age else "."
        )
        try:
            await _send(pipeline, text, RECOVERED_SIGNAL, RECOVERED_TOPIC)
        except Exception:
            logger.warning("Call-site outage recovery message failed", exc_info=True)
    return "recovered" if ended else "idle"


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
        status = await _send(pipeline, text, REMINDER_SIGNAL, REMINDER_TOPIC)
    except Exception:
        logger.warning("Call-site outage reminder failed", exc_info=True)
        status = None
    if status in (OutreachStatus.DELIVERED, OutreachStatus.REJECTED):
        _last_reminder_at = now
    else:
        _last_reminder_at = now - _REMINDER_EVERY_S + _REMINDER_RETRY_S


# ── the lever ───────────────────────────────────────────────────────────────


def _base_path() -> Path:
    return repo_root() / "config" / _CONFIG_NAME


def load_config() -> dict[str, Any]:
    """Defaults, then the repo file, then its local overlay; read every call."""
    merged = copy.deepcopy(DEFAULTS)
    base: dict[str, Any] = {}
    try:
        loaded = yaml.safe_load(_base_path().read_text()) or {}
        if isinstance(loaded, dict):
            base = loaded
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("callsite_outage_notify config unreadable at %s", _base_path())
    try:
        base = merge_local_overlay(base, _base_path())
    except Exception:
        logger.warning("callsite_outage_notify overlay merge failed", exc_info=True)
    merged.update(base)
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
    if mode is False:
        return "off"
    if mode not in MODES:
        logger.warning("callsite_outage_notify mode %r is invalid; propose_only", mode)
        return "propose_only"
    return str(mode)


def _settings(cfg: dict[str, Any]) -> dict[str, Any]:
    """The numeric settings, each falling back to its default when invalid."""
    out = dict(DEFAULTS)
    for key in ("window_minutes", "min_calls", "exhausted_share", "recent_minutes"):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
            continue
        if key == "exhausted_share" and value > 1:
            continue
        if key == "min_calls" and not isinstance(value, int):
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
        if action not in ("idle", "off", "held", "resumed", "clearing", "no-spans"):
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
