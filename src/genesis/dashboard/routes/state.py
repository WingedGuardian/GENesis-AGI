"""State endpoints: approvals, cognitive, awareness, jobs, autonomy."""

from __future__ import annotations

import asyncio
import json as _json
import logging
from datetime import UTC, datetime
from pathlib import Path

from flask import jsonify, request

from genesis.dashboard._blueprint import _async_route, blueprint

logger = logging.getLogger(__name__)

# IANA timezone names for the dashboard timezone dropdown, computed ONCE at import
# (``available_timezones()`` scans the tz database on disk — ~600 entries — so it
# must not run per request). Sorted for stable rendering; validation of a chosen
# value still happens via ``ZoneInfo(...)`` in the POST handler.
try:
    from zoneinfo import available_timezones as _available_timezones

    _TIMEZONE_OPTIONS: list[str] = sorted(_available_timezones())
except Exception:  # pragma: no cover — zoneinfo/tzdata always present on our stack
    _TIMEZONE_OPTIONS = []


def _parse_approval_rows(rows: list[dict]) -> list[dict]:
    now = datetime.now(UTC)
    parsed: list[dict] = []
    for row in rows:
        entry = dict(row)
        try:
            context = _json.loads(entry.get("context") or "{}")
        except (TypeError, ValueError):
            context = {}
        if not isinstance(context, dict):
            context = {}
        entry["context_data"] = context

        # Staleness indicator for pending approvals
        created = entry.get("created_at")
        if created and entry.get("status") == "pending":
            try:
                created_dt = datetime.fromisoformat(created)
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=UTC)
                age = now - created_dt
                age_hours = age.total_seconds() / 3600
                entry["age_hours"] = round(age_hours, 1)
                if age_hours < 4:
                    entry["freshness"] = "fresh"
                elif age_hours < 24:
                    entry["freshness"] = "aging"
                else:
                    entry["freshness"] = "stale"
            except (ValueError, TypeError):
                entry["age_hours"] = None
                entry["freshness"] = "unknown"

        parsed.append(entry)
    return parsed


@blueprint.route("/api/genesis/approvals")
@_async_route
async def pending_approvals():
    """Return pending approval requests (module proposals, etc.)."""
    from genesis.db.crud import approval_requests
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt._db is None:
        return jsonify([])

    from genesis.autonomy.approval_gate import GENERIC_REFUSED_ACTION_TYPES

    pending = await approval_requests.list_pending(rt._db)
    # Desktop-takeover rows are withheld from this queue on purpose. The cards
    # it renders are CLI-fallback cards: the template fills Fallback / Reason /
    # API Route from context keys a desktop row does not have, so the helpers
    # fall through to their hardcoded defaults and the row is presented as
    # "claude -p" / "CLI fallback requires manual approval". An owner tapping
    # Approve on that would believe they cleared a stuck dispatch while
    # actually handing over their keyboard and mouse. Desktop consent belongs
    # to the purpose-built surface that names the target window back to them.
    # A card release is approved only by its Telegram tap (payments/approval.py),
    # and a blocked task only by its own card (autonomy/task_unblock.py): the
    # generic resolve route below refuses all of these types, so a button here
    # could only fail.
    pending = [r for r in pending if r.get("action_type") not in GENERIC_REFUSED_ACTION_TYPES]
    return jsonify(_parse_approval_rows(pending))


@blueprint.route("/api/genesis/approvals/<request_id>/resolve", methods=["POST"])
@_async_route
async def resolve_approval(request_id: str):
    """Resolve a pending approval request from the dashboard."""
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    gate = getattr(rt, "_autonomous_cli_approval_gate", None)
    if not rt.is_bootstrapped or gate is None:
        return jsonify({"error": "Approval gate unavailable"}), 503

    payload = request.get_json(silent=True) or {}
    decision = str(payload.get("decision") or "").strip().lower()
    if decision not in {"approved", "rejected"}:
        return jsonify({"error": "decision must be 'approved' or 'rejected'"}), 400

    ok = await gate.resolve_request(
        request_id,
        decision=decision,
        resolved_by="dashboard",
    )
    if not ok:
        return jsonify({"error": "Approval not found or no longer pending"}), 404
    return jsonify({"id": request_id, "status": decision})


@blueprint.route("/api/genesis/approvals/approve-all", methods=["POST"])
@_async_route
async def approve_all_approvals():
    """Approve all pending approval requests at once."""
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    gate = getattr(rt, "_autonomous_cli_approval_gate", None)
    if not rt.is_bootstrapped or gate is None:
        return jsonify({"error": "Approval gate unavailable"}), 503

    count = await gate.approve_all_pending(resolved_by="dashboard:batch")
    return jsonify({"approved": count})


@blueprint.route("/api/genesis/autonomous-cli-policy")
@_async_route
async def autonomous_cli_policy():
    """Return effective autonomous CLI policy plus export status."""
    from genesis.autonomy.cli_policy import load_autonomous_cli_policy
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    exporter = getattr(rt, "_autonomous_cli_policy_exporter", None)
    if exporter is not None and hasattr(exporter, "status"):
        return jsonify(exporter.status())
    return jsonify({
        "effective_policy": load_autonomous_cli_policy().as_dict(),
        "last_export_at": None,
        "last_export_path": None,
        "last_export_error": None,
    })


@blueprint.route("/api/genesis/cognitive")
@_async_route
async def cognitive_state_endpoint():
    """Return current cognitive state: active context, state flags, health flags, session patches."""
    from genesis.db.crud import cognitive_state as cs_crud
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.db is None:
        return jsonify({"active_context": None, "state_flags": None, "health_flags": "", "session_patches": []})

    active = await cs_crud.get_current(rt.db, "active_context")
    flags_row = await cs_crud.get_current(rt.db, "state_flags")
    health_flags = await cs_crud.compute_state_flags(rt.db)
    patches = cs_crud.load_session_patches()

    # Compute narrative freshness from active_context timestamp
    freshness_seconds = None
    freshness_level = "unknown"
    if active and active.get("created_at"):
        try:
            created = datetime.fromisoformat(active["created_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            freshness_seconds = int((datetime.now(UTC) - created).total_seconds())
            if freshness_seconds < 3600 * 6:
                freshness_level = "fresh"
            elif freshness_seconds < 3600 * 48:
                freshness_level = "aging"
            else:
                freshness_level = "stale"
        except (ValueError, TypeError):
            pass

    return jsonify({
        "active_context": active,
        "state_flags": flags_row,
        "health_flags": health_flags,
        "session_patches": patches,
        "freshness_seconds": freshness_seconds,
        "freshness_level": freshness_level,
    })


@blueprint.route("/api/genesis/awareness/signals")
@_async_route
async def awareness_signals():
    """Return latest awareness tick + recent history with parsed signals/scores."""
    from genesis.db.crud import awareness_ticks as at_crud
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.db is None:
        return jsonify({"latest": None, "history": []})

    latest = await at_crud.last_tick(rt.db)
    history = await at_crud.query(rt.db, limit=12)

    def parse_tick(t):
        if not t:
            return t
        try:
            t["signals"] = _json.loads(t.get("signals_json") or "[]")
        except (ValueError, TypeError):
            t["signals"] = []
        try:
            t["scores"] = _json.loads(t.get("scores_json") or "[]")
        except (ValueError, TypeError):
            t["scores"] = []
        return t

    return jsonify({
        "latest": parse_tick(latest),
        "history": [parse_tick(t) for t in history],
    })


@blueprint.route("/api/genesis/jobs")
@_async_route
async def job_health_endpoint():
    """Return scheduled job health + observation retrieval stats."""
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.db is None:
        return jsonify({"jobs": [], "observations": {}})

    cursor = await rt.db.execute(
        "SELECT * FROM job_health ORDER BY job_name"
    )
    jobs = [dict(r) for r in await cursor.fetchall()]

    cursor = await rt.db.execute(
        "SELECT COUNT(*) as total, "
        "SUM(retrieved_count) as total_retrieved, "
        "SUM(CASE WHEN influenced_action = 1 THEN 1 ELSE 0 END) as total_influenced "
        "FROM observations"
    )
    obs_row = await cursor.fetchone()

    cursor = await rt.db.execute(
        "SELECT COUNT(*) FROM observations "
        "WHERE created_at > strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now', '-24 hours')"
    )
    obs_24h = (await cursor.fetchone())[0]

    return jsonify({
        "jobs": jobs,
        "observations": {
            "total": obs_row[0] or 0,
            "total_retrieved": obs_row[1] or 0,
            "total_influenced": obs_row[2] or 0,
            "created_24h": obs_24h,
        },
    })


@blueprint.route("/api/genesis/autonomy/config")
@_async_route
async def autonomy_config():
    """Return drive weights and depth thresholds."""
    from genesis.db.crud import depth_thresholds as dt_crud
    from genesis.runtime import GenesisRuntime

    rt = GenesisRuntime.instance()
    if not rt.is_bootstrapped or rt.db is None:
        return jsonify({"drives": [], "thresholds": []})

    thresholds = await dt_crud.list_all(rt.db)

    cursor = await rt.db.execute(
        "SELECT * FROM drive_weights ORDER BY drive_name"
    )
    drives = [dict(r) for r in await cursor.fetchall()]

    return jsonify({"drives": drives, "thresholds": thresholds})


@blueprint.route("/api/genesis/essential-knowledge")
def essential_knowledge_endpoint():
    """Return essential knowledge markdown content."""
    ek_path = Path.home() / ".genesis" / "essential_knowledge.md"
    if not ek_path.exists():
        return jsonify({"content": None, "error": "Essential knowledge not generated yet"})
    try:
        content = ek_path.read_text()
        mtime = datetime.fromtimestamp(ek_path.stat().st_mtime, tz=UTC).isoformat()
        return jsonify({"content": content, "updated_at": mtime})
    except OSError as e:
        logger.warning("Failed to read essential knowledge: %s", e)
        return jsonify({"content": None, "error": "Failed to read essential knowledge file"})




def _start_clock_alignment() -> str:
    """Start genesis-tz-align.service: ``started``, or ``unavailable`` when the
    unit is absent or systemd cannot be reached. ``--no-block``: the oneshot
    would otherwise hold the request for the whole SSH round trip."""
    import subprocess

    from genesis.util.systemd import systemctl_env

    try:
        r = subprocess.run(
            ["systemctl", "--user", "start", "--no-block", "genesis-tz-align.service"],
            capture_output=True,
            text=True,
            timeout=10,
            env=systemctl_env(),
        )
    except (subprocess.TimeoutExpired, OSError):
        return "unavailable"
    if r.returncode != 0:
        logger.warning("could not start genesis-tz-align.service: %s", r.stderr.strip())
        return "unavailable"
    return "started"


@blueprint.route("/api/genesis/settings/timezone", methods=["GET", "POST"])
@_async_route
async def settings_timezone():
    """Get or set the user's display + schedule timezone.

    genesis.yaml ``timezone`` is the authoritative source (``user_timezone()``
    reads it first; ``USER_TIMEZONE`` env is only a deprecated fallback), so this
    write actually takes effect.

    GET: returns {"timezone": <current IANA tz>, "options": [<IANA tz>, ...]} —
         the current value plus the full zone list for the dropdown.
    POST: {"timezone": <IANA tz name>} → validates, writes to genesis.yaml,
          invalidates caches + reloads. Takes effect immediately for display;
          scheduler CronTrigger timezones re-bind on the next restart. Also starts
          genesis-tz-align.service, which moves the host and container clocks
          (``clock_alignment``: started|unavailable, or unchanged when the zone was
          already the chosen one).
    """
    from genesis.env import user_timezone

    if request.method == "GET":
        return jsonify({"timezone": user_timezone(), "options": _TIMEZONE_OPTIONS})

    payload = request.get_json(silent=True) or {}
    new_tz = (payload.get("timezone") or "").strip()  # tolerate {"timezone": null}
    if not new_tz:
        return jsonify({"error": "timezone is required"}), 400

    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(new_tz)
    except (ZoneInfoNotFoundError, KeyError):
        return jsonify({"error": f"Invalid timezone: {new_tz}"}), 400

    # Write to genesis.yaml
    import shutil
    import tempfile

    from genesis._config_overlay import ConfigWriteLockError, config_write_lock
    from genesis.dashboard._gate_paths import (
        LOCK_WAKES_GATE_ERROR,
        created_by_mkdir,
        lock_wakes_gate,
        on_gate_chain,
        wakes_gate,
    )

    cfg_path = Path.home() / ".genesis" / "config" / "genesis.yaml"
    malformed_backup: str | None = None
    clock_change = True
    if lock_wakes_gate():
        return jsonify({"error": LOCK_WAKES_GATE_ERROR}), 403
    try:
        async with config_write_lock():
            # The same lock as the settings writers, so this read-modify-write
            # and the check below cannot interleave with theirs.
            #
            # The mkdir below creates a missing config dir; creating it can wake
            # a dormant gate lookup link that walks through it, changing the
            # approval policy unasked. Refused before anything is created.
            if any(wakes_gate(d) for d in created_by_mkdir(cfg_path.parent)):
                from genesis.dashboard.routes.settings import CREATES_GATE_DIR_ERROR

                return jsonify({"error": CREATES_GATE_DIR_ERROR}), 403
            # The replace below swaps the genesis.yaml entry: refused, as the
            # settings writers refuse, when that entry is on the gate's chain.
            try:
                on_chain = on_gate_chain(cfg_path.parent.resolve() / cfg_path.name)
            except (OSError, RuntimeError):
                on_chain = True  # unresolvable: refuse rather than guess
            if on_chain:
                return jsonify({
                    "error": "genesis.yaml is the approval gate's policy file (or on the "
                    "path the gate loads it through); fix the link first",
                }), 403

            import yaml
            existing = {}
            if cfg_path.is_file():
                with cfg_path.open() as fh:
                    loaded = yaml.safe_load(fh)
                # `or {}` covers an empty file but keeps a truthy non-mapping root, and
                # the assignment below would then TypeError into an opaque 500. This
                # dropdown is the recovery surface for a broken genesis.yaml, so it has
                # to survive the one file the operator has just broken.
                #
                # BUT SURVIVING MUST NOT MEAN DELETING. Coercing a non-mapping root to
                # {} and then writing the file back replaces whatever was in it with a
                # lone timezone key — so a stray top-level list carrying real network /
                # github / custom settings would be destroyed by the very control
                # documented as the way to recover. That is worse than the 500 it
                # replaced, which at least left the file intact. Side the original
                # first, and tell the operator where it went.
                if not isinstance(loaded, dict):
                    # Second-resolution timestamps COLLIDE: two malformed writes in
                    # the same second would have the second overwrite the first
                    # backup, losing the very content the backup exists to preserve.
                    # Find a free name instead of trusting the clock to be unique.
                    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
                    backup = cfg_path.with_suffix(f".malformed-{stamp}.yaml")
                    suffix = 2
                    while backup.exists():
                        backup = cfg_path.with_suffix(f".malformed-{stamp}-{suffix}.yaml")
                        suffix += 1
                    shutil.copy2(cfg_path, backup)
                    malformed_backup = str(backup)
                    logger.warning(
                        "genesis.yaml root is %s, not a mapping — copied the original to %s "
                        "before writing the timezone; its other settings are NOT carried over.",
                        type(loaded).__name__,
                        backup,
                    )
                existing = loaded if isinstance(loaded, dict) else {}
            # Clock alignment moves the HOST clock too, so it starts only for a real
            # change: a new zone, or a zone not yet marked chosen (a UTC placeholder).
            clock_change = (
                existing.get("timezone") != new_tz or existing.get("timezone_chosen") is not True
            )
            existing["timezone"] = new_tz
            # A chosen UTC is otherwise indistinguishable from the shipped
            # placeholder, which clock alignment never applies (tz_align_config).
            existing["timezone_chosen"] = True
            # Ensure the config dir exists — on an install that never ran
            # setup-local-config, ~/.genesis/config/ may be absent and the dropdown
            # is the first thing to create genesis.yaml. 0o700 matches the personal
            # config-dir posture (genesis.yaml holds no secrets, but stay tight).
            cfg_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp_fd, tmp_path = tempfile.mkstemp(
                dir=str(cfg_path.parent), suffix=".yaml.tmp",
            )
            try:
                import os
                with os.fdopen(tmp_fd, "w") as f:
                    yaml.dump(existing, f, default_flow_style=False)
                os.replace(tmp_path, str(cfg_path))
            except Exception:
                import contextlib
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)  # don't mask the original error if cleanup fails
                raise
    except ConfigWriteLockError:
        logger.warning("Could not lock local configuration for the timezone", exc_info=True)
        return jsonify({"error": "Could not lock the local configuration directory"}), 503
    except Exception as exc:
        logger.error("Failed to write timezone config: %s", exc, exc_info=True)
        return jsonify({"error": "Failed to write config"}), 500

    # Invalidate caches
    from genesis.env import _invalidate_local_config
    _invalidate_local_config()

    from genesis.util.tz import reload as tz_reload
    effective = tz_reload()

    payload = {
        "timezone": effective,
        "note": "Scheduler timezone updates on next restart",
        # The system clocks follow through scripts/tz_align.sh, which reads the
        # zone and the tz_align lever itself.
        "clock_alignment": (
            await asyncio.to_thread(_start_clock_alignment) if clock_change else "unchanged"
        ),
    }
    if malformed_backup:
        # Surfaced, never silent: the operator's other settings were NOT carried
        # into the rewritten file, and they need to know where the original went.
        payload["warning"] = (
            "genesis.yaml had a malformed (non-mapping) root. The original was copied to "
            f"{malformed_backup} and the file was rewritten with only the timezone — "
            "any other settings it contained must be restored by hand from that copy."
        )
    return jsonify(payload)
